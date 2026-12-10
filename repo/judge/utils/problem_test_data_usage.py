from pathlib import Path, PurePosixPath
from stat import S_ISLNK, S_ISREG

from judge.models import ProblemTestDataUsage, problem_data_storage


def _dataset_paths(problem, data):
    fields = [data.zipfile, data.generator]
    if data.checker == 'bridged':
        fields.append(data.custom_checker)
    if data.grader in ('interactive', 'signature'):
        fields.append(data.custom_grader)
    if data.grader == 'signature':
        fields.append(data.custom_header)

    paths = {'init.yml'}
    for field in filter(None, fields):
        name = PurePosixPath(field.name)
        if len(name.parts) < 2 or name.parts[0] != problem.code or '..' in name.parts:
            return None
        paths.add(PurePosixPath(*name.parts[1:]).as_posix())
    return paths


def _dataset_size(problem, paths, manifest):
    if manifest is not None:
        if not isinstance(manifest, dict):
            return None
        sizes = {
            file['path']: file['size'] for file in (manifest.get('files') or ())
            if isinstance(file, dict) and isinstance(file.get('path'), str)
            and isinstance(file.get('size'), int) and file['size'] >= 0
        }
        if paths.issubset(sizes):
            return sum(sizes[path] for path in paths)
        return None

    folder = Path(problem_data_storage.path(problem.code))
    try:
        files = [(folder / path).lstat() for path in paths]
    except OSError:
        return None
    if all(S_ISREG(file.st_mode) or S_ISLNK(file.st_mode) for file in files):
        return sum(file.st_size for file in files)
    return None


def save_test_data_usage(problem, data, manifest=None):
    """Measure the applied dataset. Caller holds the problem and files stable."""
    if data is None or data.archive_source_problem_id not in (None, problem.pk):
        return False
    if data.tests_applied_empty:
        size = 0
    else:
        paths = _dataset_paths(problem, data)
        if paths is None:
            return False
        size = _dataset_size(problem, paths, manifest)
        if size is None:
            return False
    ProblemTestDataUsage.objects.update_or_create(
        problem=problem, defaults={'size_bytes': size},
    )
    return True
