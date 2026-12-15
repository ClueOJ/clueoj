"""Local stdio MCP server for ClueOJ's problem authoring API."""

import json
import os
import re
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, StrictBool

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


def call_api(method, path, **kwargs):
    base_url = os.environ.get('CLUEOJ_AUTHORING_URL', '').rstrip('/')
    token = os.environ.get('CLUEOJ_AUTHORING_TOKEN', '')
    if not base_url or not token:
        raise ToolError('Set CLUEOJ_AUTHORING_URL and CLUEOJ_AUTHORING_TOKEN in the MCP server environment.')
    try:
        with httpx2.Client(base_url=f'{base_url}/api/authoring/v1/', follow_redirects=False,
                           headers={'X-ClueOJ-Authoring-Token': token}, timeout=120) as client:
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
    """Read a problem's name, statement, statement visibility and stored PDF URL.

    Supports public and private problems with is_organization_private=false, including mirrors.
    The response includes classification and points. Only non-mirrors include test_data and sources.
    """
    return call_api('GET', problem_path(code))


@mcp.tool(annotations=ToolAnnotations(idempotent_hint=True), structured_output=True)
def update_problem_draft(code: str, group_id: int | None = None, type_ids: list[int] | None = None,
                         points: float | None = None, name: str | None = None,
                         description: str | None = None,
                         show_statement: StrictBool | Literal[0, 1] | None = None) -> dict[str, Any]:
    """Update an existing problem's name, Markdown statement, visibility, classification or points.

    Supports public and private problems with is_organization_private=false, including mirrors.
    Omit fields to keep their values. An empty description clears the statement text. [] clears types.
    Set show_statement to false or 0 to hide the statement, or true or 1 to show it.
    """
    updates = {'group_id': group_id, 'type_ids': type_ids, 'points': points, 'name': name,
               'description': description, 'show_statement': show_statement}
    data = {key: value for key, value in updates.items() if value is not None}
    return call_api('PATCH', problem_path(code) + '/metadata', json=data)


@mcp.tool(structured_output=True)
def apply_test_data(code: str, zip_path: str, groups: list[TestGroup]) -> dict[str, Any]:
    """Apply ordered test groups using a ZIP on the computer running this local MCP server."""
    path = Path(zip_path).expanduser()
    if not path.is_file():
        raise ToolError('zip_path must point to a local ZIP file.')
    endpoint = problem_path(code) + '/tests'
    with path.open('rb') as archive:
        return call_api('POST', endpoint, files={'test_archive': (path.name, archive, 'application/zip')},
                        data={'groups': json.dumps([group.model_dump(exclude_none=True) for group in groups])})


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


if __name__ == '__main__':
    mcp.run(transport='stdio')
