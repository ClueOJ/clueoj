# Soạn bài nháp bằng API và MCP

API dùng token của superuser đang hoạt động. Bài có sẵn do OJ quản lý test
được xem và sửa khi có `is_organization_private=false`, kể cả bài công khai
hoặc bài có liên kết tổ chức. Bài mới được tạo riêng tư với tất cả superuser
làm curator.

## Quản lý trong Django Admin

Trong mục **MCP**, superuser có thể đặt tên token theo máy hoặc MCP client,
chọn chủ token, thời điểm hết hạn và các thao tác được phép. Sao chép bí mật ở
màn hình cấp token. Cơ sở dữ liệu chỉ lưu giá trị băm. Danh sách MCP hiển thị
lần dùng gần nhất và có thao tác **Revoke selected MCP tokens** để thu hồi.
Quyền mới và trạng thái thu hồi áp dụng khi API nhận yêu cầu tiếp theo.
Chọn **Upload image** (`upload_image`) cho bot cần tải ảnh lên ClueOJ.

**API request log** hiển thị tài khoản, token, thao tác, mã bài, ID invocation
hoặc submission, mã HTTP và thời gian xử lý. Mỗi yêu cầu ghi và mỗi lỗi của
token xác định được có một dòng riêng. Các lượt đọc thành công cùng tài nguyên
được gộp theo token và giờ UTC, với số lượt gọi và thời gian trung bình. Nhật ký
chỉ lưu metadata.

Token ký từ bản thử trước cần được cấp lại để đăng ký với mục **MCP**.

## Cấp token qua dòng lệnh và chạy MCP

Trong môi trường Django của ClueOJ, chạy:

```sh
python manage.py generate_authoring_token USERNAME
```

Token mới mặc định hết hạn sau 24 giờ. Có thể đặt `DMOJ_AUTHORING_TOKEN_TTL`
theo giây trong Django settings hoặc chọn ngày hết hạn trong Admin. Lệnh nhận
`--name` để đặt tên và có thể lặp `--scope` để giới hạn thao tác. Với HTTP API, truyền token qua header
`X-ClueOJ-Authoring-Token`. Dùng HTTPS khi kết nối tới OJ qua mạng.

Trên máy chạy MCP client, cài dependency trong môi trường Python 3.11 trở lên:

```sh
python -m venv .venv-authoring
.venv-authoring/bin/python -m pip install -r scripts/requirements-authoring-mcp.txt
```

Đăng ký server stdio với command là đường dẫn tuyệt đối tới
`.venv-authoring/bin/python` và một đối số là đường dẫn tuyệt đối tới
`scripts/authoring_mcp.py`. Trong cấu hình môi trường của riêng server, đặt:

- `CLUEOJ_AUTHORING_URL` là URL gốc của OJ, ví dụ `https://oj.example.org`.
- `CLUEOJ_AUTHORING_TOKEN` là token vừa cấp.

## Luồng làm việc

| MCP tool | HTTP dưới `/api/authoring/v1/` | Dữ liệu |
|---|---|---|
| `list_problem_taxonomy` | `GET taxonomy` | Tra nhóm bài và dạng đề kèm `id`, `name` và `full_name`. Cần quyền `read_taxonomy`. |
| `upload_image` | `POST images` | Dùng `image_path` trên máy chạy MCP. HTTP nhận một file multipart `image`. Trả `url` nội bộ. Cần quyền `upload_image`. |
| `create_problem_draft` | `POST problems` | JSON có `code`, `name`, `description` (Markdown). Tùy chọn `time_limit` theo giây, `memory_limit` theo KiB, `points`, `partial`, `languages`, `group_id` và `type_ids`. |
| `get_problem_draft` | `GET problems/{code}` | `name`, `description`, `pdf_url`, `group_id`, `type_ids`, `points`. Bài thường có thêm `test_data` và `sources`. Cần quyền `read_draft`. |
| `update_problem_draft` | `PATCH problems/{code}/metadata` | JSON có ít nhất một trong `name`, `description`, `pdf_url`, `group_id`, `type_ids` và `points`. Cần quyền `update_draft`. |
| `apply_test_data` | `POST problems/{code}/tests` | Multipart có `test_archive`, chuỗi JSON `groups` và tùy chọn `checker_settings`, `custom_checker`. |
| `update_test_checker` | `POST problems/{code}/tests/checker` | Quyền `apply_tests`. Gửi các trường checker dưới dạng JSON hoặc multipart với `custom_checker` và `checker_settings` khi tải file. |
| `configure_invocation_sources` | `POST problems/{code}/sources` | JSON có mảng `sources`. Mỗi phần tử gồm `filename`, `source`, `language`, `overall` và tùy chọn `subtasks`. |
| `run_invocation` | `POST problems/{code}/invocations` | JSON có `source_ids` và UUID `request_key`. Gửi lại cùng khóa cho cùng lượt chạy để nhận lại ID cũ. Lượt chạy chủ động mới dùng UUID mới. |
| `get_invocation_report` | `GET problems/{code}/invocations/{id}` | Trạng thái, đối chiếu kỳ vọng toàn bài và từng nhóm, lỗi biên dịch hoặc dispatch. Dùng `offset` và `limit` (tối đa 200) để lấy thêm dòng chi tiết. |
| `unlock_tests` | `POST problems/{code}/tests/unlock` | Mở khóa để Apply bộ test thay thế. Có thể hủy submission đang chấm trên bộ test đó. |
| `submit_solution` | `POST problems/{code}/submissions` | Multipart có file `source` và UUID `request_key` tùy chọn. Cần quyền `submit_solution`. HTTP 202 trả trạng thái hiện tại và `submission_id`. |
| `get_submission_result` | `GET problems/{code}/submissions/{submission_id}` | Kết quả chung hoặc đọc `detail=subtasks` và `detail=cases` với phân trang. Cần quyền `read_submission`. |

Để chọn Nhóm bài và Dạng đề, lấy ID từ `groups` và `types` trong kết quả
`list_problem_taxonomy`. Gửi một `group_id` và danh sách `type_ids` khi tạo
hoặc sửa bài đã có. Gửi `type_ids: []` để bỏ hết Dạng đề. Khi sửa, bot chỉ
cần gửi các trường muốn đổi. `points` là Điểm của bài.

Với bài đã có, `name` đặt tên bài và `description` thay nội dung Markdown.
Gửi `description=""` để xoá nội dung đề. `get_problem_draft` trả tên và nội
dung đã lưu. Bot dùng các quyền `read_draft` và `update_draft`
cho cả bài công khai lẫn bài nháp đủ phạm vi.

Với bài mirror có `is_organization_private=false`, hai tool đọc và sửa metadata
của chính bài mirror. `get_problem_draft` trả metadata và `pdf_url`. Các trường
`test_data` và `sources` được bỏ khỏi kết quả. Nạp hoặc mở khóa test, sửa checker, tải source,
chạy invocation và đọc báo cáo qua MCP đều trả `404` cho bài mirror.

Dùng `update_problem_draft` với quyền `update_draft` để đặt `pdf_url` thành URL
HTTP(S) hoặc đường dẫn nội bộ. Gửi `""` để xoá liên kết. `get_problem_draft` trả
nguyên giá trị đã lưu. Với đường dẫn tương đối, dùng URL gốc của OJ để lấy URL đầy đủ.

`apply_test_data` nhận `checker`, `checker_type`, `treat_checker_points_as_percentage`
và tùy chọn `custom_checker_path`. Dùng `checker=bridged` để chọn checker tùy chỉnh
và chỉ đặt cờ phần trăm với `checker_type=testlib`. Với bộ test đã có, gọi
`unlock_tests` rồi `update_test_checker` để giữ nguyên ZIP và các case. Giá trị
checker sau khi Apply có trong `test_data` của `get_problem_draft`.

Để chèn ảnh, gọi `upload_image` với `image_path` của một file PNG, JPEG hoặc
GIF tối đa 10 MiB. OJ lưu ảnh bằng kho Martor hiện có và trả đường dẫn như
`/martor/<uuid>.png`. Chèn `![Sơ đồ](/martor/<uuid>.png)` vào `description`.

Ví dụ tham số cho `update_problem_draft`.

```json
{"code": "mcp_cong_hai_so", "name": "Cộng hai số", "description": "Đọc hai số nguyên và in tổng."}
```

Ví dụ giá trị `groups`. Khai báo đường dẫn chính xác trong ZIP, theo thứ tự chạy.
Với `sum`, `weight` là trọng số tương đối của test trong nhóm và mặc định là 1.
Số nhóm trong cấu hình kỳ vọng bắt đầu từ 1.

```json
[
  {"points": 30, "mode": "sum", "tests": [
    {"input": "small/01.in", "output": "small/01.out", "weight": 1}
  ]},
  {"points": 70, "mode": "min", "tests": [
    {"input": "large/02.in", "output": "large/02.out"}
  ]}
]
```

Ví dụ một phần tử của `sources`:

```json
{
  "filename": "reference.py",
  "source": "print(input())",
  "language": "PY3",
  "overall": "AC",
  "subtasks": {"1": "AC", "2": "AC"}
}
```

Sau khi Apply thành công, ClueOJ khóa bộ test và tạo manifest. Judge dùng
filesystem chung nhận thông báo cập nhật từ external-storage. Với local setup
không có storage, gọi `POST /update/problems` qua địa chỉ private theo
[hướng dẫn triển khai judge](judge-deployment.md#local-chưa-bật-external-storage).
Judge remote tiếp tục dùng cơ chế đồng bộ manifest của ClueOJ.

Poll báo cáo tới khi `finished` là `true`. Đọc `dispatch_error` nếu lượt chấm
chưa tiến triển. Thay layout nhóm có thể làm kỳ vọng theo nhóm của source cũ
hết hiệu lực. Có thể cập nhật kỳ vọng đó trong giao diện Invocations. Bản đầu
nhận bộ test tĩnh đã tạo sẵn và dùng checker/grader hiện có của bài.

## Nộp bài luyện tập

Bật **Submit solution** (`submit_solution`) và **Read submission result** (`read_submission`)
trong **Allowed actions** của token. Lượt nộp đứng tên tài khoản sở hữu token và xuất hiện như
lượt luyện tập thông thường trên OJ. Tool đọc kết quả của các lượt MCP do cùng tài khoản nộp.

Gọi `submit_solution` với mã bài và đường dẫn tới file UTF-8, tối đa 64 KiB, trên máy chạy
MCP.

```json
{
  "code": "mcp_cong_hai_so",
  "source_path": "/duong/dan/solution.cpp",
  "request_key": "b7fba948-fbed-4d0d-9a7d-e12580ccb566",
  "wait_seconds": 20
}
```

File `.cpp` dùng C++20 (`CPP20`), file `.py` dùng PyPy3 (`PYPY3`). Bot có thể nộp bài công
khai, bài nháp và bài mirror có `is_organization_private=false` nếu bài cho phép ngôn ngữ đó.
Với bài VJudge, cần có ánh xạ cho đúng runtime. Lượt nộp luyện tập tuân theo trạng thái bộ
test, phiên thi offline và bài thuộc contest mà tài khoản đang tham gia.

Mặc định, tool chờ kết quả tối đa 20 giây. Dùng `wait_seconds=0` để chỉ lấy ID ngay, hoặc đặt
tối đa 60 giây. Kết quả có `submission_id`, `url`, `language`, `status`, `done`, `result`,
`points`, `case_points`, `case_total`, `time` theo giây, `memory` theo KiB và `error` nếu
judge cung cấp. Khi `done=false` hoặc có `poll_error`, gọi `get_submission_result` với `code`
và `submission_id` để đọc lại. Nếu cần thử lại thao tác nộp sau lỗi kết nối, dùng lại cùng
UUID `request_key` và cùng nội dung file với token đã gửi.

Dùng `detail="subtasks"` để lấy verdict và điểm chốt của từng subtask, hoặc
`detail="cases"` để đọc từng case đã được judge ghi nhận. Ở chế độ `cases`,
có thể lọc bằng `batch_id`, với `0` là các case đứng riêng. Dùng `next_offset`
để phân trang, với `limit` từ 1 đến 200. Xem ví dụ trong
[hướng dẫn bot nộp bài luyện tập](mcp-practice-bot.md#đọc-theo-subtask-hoặc-từng-case).
