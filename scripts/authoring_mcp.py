"""Local stdio MCP server for ClueOJ's problem authoring API."""

import json
import os
import re
from contextlib import ExitStack
from pathlib import Path
from time import monotonic, sleep
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, StrictBool

mcp = MCPServer('ClueOJ Authoring')
read_only = ToolAnnotations(read_only_hint=True)


class TestCase(BaseModel):
    model_config = ConfigDict(extra='forbid')
    input: str
    output: str
    weight: int | None = None


class TestGroup(BaseModel):
    model_config = ConfigDict(extra='forbid')
    points: int
    mode: Literal['sum', 'min']
    tests: list[TestCase]


class InvocationSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    filename: str
    source: str
    language: str
    overall: Literal['AC', 'PAC', 'AC/TL', 'WA', 'TLE', 'RJ', 'SKIP']
    subtasks: dict[str, str] | None = None


def problem_path(code):
    if not re.fullmatch(r'[a-z0-9_]{1,32}', code):
        raise ToolError('A valid ClueOJ problem code is required.')
    return f'problems/{code}'


def call_api(method, path, *, timeout=120, **kwargs):
    base_url = os.environ.get('CLUEOJ_AUTHORING_URL', '').rstrip('/')
    token = os.environ.get('CLUEOJ_AUTHORING_TOKEN', '')
    if not base_url or not token:
        raise ToolError('Set CLUEOJ_AUTHORING_URL and CLUEOJ_AUTHORING_TOKEN in the MCP server environment.')
    try:
        with httpx2.Client(base_url=f'{base_url}/api/authoring/v1/', follow_redirects=False,
                           headers={'X-ClueOJ-Authoring-Token': token}, timeout=timeout) as client:
            response = client.request(method, path, **kwargs)
    except httpx2.RequestError as exc:
        raise ToolError(f'ClueOJ request failed ({type(exc).__name__}).') from None
    try:
        result = response.json()
    except ValueError:
        raise ToolError(f'ClueOJ returned HTTP {response.status_code} without a JSON response.') from None
    if not response.is_success:
        error = result.get('error') if isinstance(result, dict) else None
        if isinstance(error, dict) and 'message' in error and 'code' in error:
            raise ToolError(f"ClueOJ HTTP {response.status_code} [{error['code']}] {error['message']}")
        raise ToolError(f'ClueOJ returned HTTP {response.status_code}.')
    return result


@mcp.tool(annotations=read_only, structured_output=True)
def list_problem_taxonomy() -> dict[str, Any]:
    """List problem groups and types with IDs, short names and full names."""
    return call_api('GET', 'taxonomy')


@mcp.tool(structured_output=True)
def upload_image(image_path: str) -> dict[str, Any]:
    """Upload a local PNG, JPEG or GIF image up to 10 MiB and return its ClueOJ URL."""
    path = Path(image_path).expanduser()
    if not path.is_file():
        raise ToolError('image_path must point to a local image file.')
    with path.open('rb') as image:
        return call_api('POST', 'images', files={'image': (path.name, image)})


@mcp.tool(structured_output=True)
def create_problem_draft(code: str, name: str, description: str, time_limit: float = 1,
                         memory_limit: int = 65536, points: float = 10, partial: bool = True,
                         languages: list[str] | None = None, group_id: int | None = None,
                         type_ids: list[int] | None = None) -> dict[str, Any]:
    """Create a private draft with a Markdown description and memory_limit in KiB.

    Choose optional group_id and type_ids from list_problem_taxonomy.
    """
    data = {'code': code, 'name': name, 'description': description, 'time_limit': time_limit,
            'memory_limit': memory_limit, 'points': points, 'partial': partial}
    optional = {'languages': languages, 'group_id': group_id, 'type_ids': type_ids}
    data.update({key: value for key, value in optional.items() if value is not None})
    return call_api('POST', 'problems', json=data)


@mcp.tool(annotations=read_only, structured_output=True)
def get_problem_draft(code: str) -> dict[str, Any]:
    """Read a problem's name, statement and stored PDF URL.

    Supports public and private problems with is_organization_private=false, including mirrors.
    The response includes classification and points. Only non-mirrors include test_data and sources.
    """
    return call_api('GET', problem_path(code))


@mcp.tool(annotations=ToolAnnotations(idempotent_hint=True), structured_output=True)
def update_problem_draft(code: str, group_id: int | None = None, type_ids: list[int] | None = None,
                         points: float | None = None, name: str | None = None,
                         description: str | None = None, pdf_url: str | None = None) -> dict[str, Any]:
    """Update a problem's name, Markdown statement, PDF URL, classification or points.

    Supports public and private problems with is_organization_private=false, including mirrors.
    Omit fields to keep their values. Use an empty string to clear description or pdf_url. [] clears types.
    pdf_url accepts an HTTP(S) URL or a path on ClueOJ.
    """
    updates = {'group_id': group_id, 'type_ids': type_ids, 'points': points, 'name': name,
               'description': description, 'pdf_url': pdf_url}
    data = {key: value for key, value in updates.items() if value is not None}
    return call_api('PATCH', problem_path(code) + '/metadata', json=data)


def open_upload(stack, path, argument):
    path = Path(path).expanduser()
    if not path.is_file():
        raise ToolError(f'{argument} must point to a local file.')
    return path.name, stack.enter_context(path.open('rb'))


def checker_options(checker, checker_type, treat_checker_points_as_percentage):
    options = {'checker': checker, 'checker_type': checker_type,
               'treat_checker_points_as_percentage': treat_checker_points_as_percentage}
    return {key: value for key, value in options.items() if value is not None}


@mcp.tool(structured_output=True)
def apply_test_data(code: str, zip_path: str, groups: list[TestGroup], checker: str | None = None,
                    checker_type: str | None = None, treat_checker_points_as_percentage: StrictBool | None = None,
                    custom_checker_path: str | None = None) -> dict[str, Any]:
    """Apply ordered test groups from a local ZIP, optionally setting the checker.

    For a custom checker, use checker=bridged and pass the local .cpp, .pas or .java file if needed.
    checker_type selects the custom checker protocol. Only testlib uses the percentage flag.
    """
    endpoint = problem_path(code) + '/tests'
    options = checker_options(checker, checker_type, treat_checker_points_as_percentage)
    data = {'groups': json.dumps([group.model_dump(exclude_none=True) for group in groups])}
    if options:
        data['checker_settings'] = json.dumps(options)
    with ExitStack() as stack:
        files = {'test_archive': open_upload(stack, zip_path, 'zip_path')}
        if custom_checker_path is not None:
            files['custom_checker'] = open_upload(stack, custom_checker_path, 'custom_checker_path')
        return call_api('POST', endpoint, files=files, data=data)


@mcp.tool(structured_output=True)
def update_test_checker(code: str, checker: str | None = None, checker_type: str | None = None,
                        treat_checker_points_as_percentage: StrictBool | None = None,
                        custom_checker_path: str | None = None) -> dict[str, Any]:
    """Apply checker changes to existing tests. Unlock them first. Their ZIP and cases are reused.

    checker selects a built-in checker or bridged. checker_type selects the custom checker protocol.
    Only testlib uses treat_checker_points_as_percentage. Omit custom_checker_path to reuse the file.
    """
    endpoint = problem_path(code) + '/tests/checker'
    options = checker_options(checker, checker_type, treat_checker_points_as_percentage)
    if custom_checker_path is None:
        return call_api('POST', endpoint, json=options)
    with ExitStack() as stack:
        upload = open_upload(stack, custom_checker_path, 'custom_checker_path')
        return call_api('POST', endpoint, files={'custom_checker': upload}, data={'checker_settings': json.dumps(options)})


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True), structured_output=True)
def unlock_tests(code: str) -> dict[str, Any]:
    """Open a problem for test replacement and abort any submissions still grading its tests."""
    return call_api('POST', problem_path(code) + '/tests/unlock')


@mcp.tool(structured_output=True)
def configure_invocation_sources(code: str, sources: list[InvocationSource]) -> dict[str, Any]:
    """Upload source text and expected verdicts. Group expectations use one-based group numbers."""
    return call_api('POST', problem_path(code) + '/sources',
                    json={'sources': [source.model_dump(exclude_none=True) for source in sources]})


@mcp.tool(annotations=ToolAnnotations(idempotent_hint=True), structured_output=True)
def run_invocation(code: str, source_ids: list[UUID], request_key: UUID) -> dict[str, Any]:
    """Queue selected sources. Reuse request_key to retry the same request without a duplicate run."""
    return call_api('POST', problem_path(code) + '/invocations',
                    json={'source_ids': [str(value) for value in source_ids], 'request_key': str(request_key)})


@mcp.tool(annotations=read_only, structured_output=True)
def get_invocation_report(code: str, invocation_id: UUID, offset: int = 0, limit: int = 0) -> dict[str, Any]:
    """Read invocation progress, results and mismatches. Set limit to 1–200 to include detailed rows."""
    return call_api('GET', f'{problem_path(code)}/invocations/{invocation_id}',
                    params={'offset': offset, 'limit': limit})


@mcp.tool(structured_output=True)
def submit_solution(code: str, source_path: str, request_key: UUID | None = None,
                    wait_seconds: Annotated[int, Field(ge=0, le=60)] = 20) -> dict[str, Any]:
    """Submit a local .cpp (C++20) or .py (PyPy3) file for practice.

    Return the verdict if judging finishes during the wait. Use get_submission_result when done is false.
    The token needs read_submission to wait for results. Set wait_seconds=0 for only a submission receipt.
    Reuse the same request_key and file when retrying a request that may have reached ClueOJ.
    """
    path = problem_path(code) + '/submissions'
    with ExitStack() as stack:
        file = open_upload(stack, source_path, 'source_path')
        data = {'request_key': str(request_key)} if request_key is not None else None
        result = call_api('POST', path, files={'source': file}, data=data)

    deadline = monotonic() + wait_seconds
    while not result['done']:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            result = call_api('GET', f'{path}/{result["submission_id"]}', timeout=min(remaining, 5))
        except ToolError as exc:
            # The upload succeeded. Preserve the ID so a failed poll never looks like a failed submit.
            return {**result, 'poll_error': str(exc)}
        if not result['done']:
            sleep(min(1, max(0, deadline - monotonic())))
    return result


@mcp.tool(annotations=read_only, structured_output=True)
def get_submission_result(code: str, submission_id: PositiveInt,
                          detail: Literal['summary', 'subtasks', 'cases'] = 'summary', offset: NonNegativeInt = 0,
                          limit: Annotated[int, Field(ge=1, le=200)] = 100,
                          batch_id: NonNegativeInt | None = None) -> dict[str, Any]:
    """Read an MCP submission by the token owner. Summary is the default.

    Choose detail=subtasks for finalized subtask scores or detail=cases for individual results.
    For cases, batch_id selects one subtask, and batch_id=0 selects standalone cases.
    For either list, use next_offset to fetch the next page.
    """
    params = {'detail': detail, 'offset': offset, 'limit': limit}
    if batch_id is not None:
        params['batch_id'] = batch_id
    return call_api('GET', f'{problem_path(code)}/submissions/{submission_id}', params=params)


if __name__ == '__main__':
    mcp.run(transport='stdio')
