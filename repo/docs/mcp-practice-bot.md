# Bot nộp bài luyện tập qua ClueOJ MCP

Bot nhận mã bài và file lời giải, nộp bài bằng `submit_solution`, rồi đọc verdict bằng `get_submission_result`. Lượt nộp đứng tên tài khoản sở hữu token và được ghi nhận như một lượt luyện tập trên ClueOJ.

## Token và kết nối

Nhờ quản trị viên cấp một token riêng trong Django Admin → MCP, với chủ token là superuser đang hoạt động. Chỉ bật hai quyền sau.

| Quyền token | Tool MCP |
|---|---|
| **Submit solution** (`submit_solution`) | `submit_solution` |
| **Read submission result** (`read_submission`) | `get_submission_result` |

Giữ token trong kho bí mật hoặc cấu hình riêng của bot. Nếu cấu hình MCP client có danh sách tool được phép, chỉ bật hai tool trong bảng. Quyền thực tế được kiểm tra theo token ở mỗi lần gọi.

Trên máy chạy bot, vào thư mục gốc của checkout ClueOJ. Dùng Python 3.11 trở lên.

```sh
python3 -m venv .venv-authoring
.venv-authoring/bin/python -m pip install -r scripts/requirements-authoring-mcp.txt
```

Khai báo MCP server với transport **stdio**. Dùng đường dẫn tuyệt đối cho command và script dưới đây. Cấp token cho tiến trình qua biến môi trường.

| Cấu hình | Giá trị |
|---|---|
| Command | `/duong/dan/clueoj/.venv-authoring/bin/python` |
| Arguments | `/duong/dan/clueoj/scripts/authoring_mcp.py` |
| `CLUEOJ_AUTHORING_URL` | `https://oj.clue.edu.vn` |
| `CLUEOJ_AUTHORING_TOKEN` | Token được cấp cho bot |

## Nộp file và lấy ID

Gọi `submit_solution` với `code` và `source_path`. File phải nằm trên máy chạy MCP, dùng UTF-8 và tối đa 64 KiB. Đuôi `.cpp` chọn C++20 (`CPP20`), đuôi `.py` chọn PyPy3 (`PYPY3`). Bot có thể nộp bài công khai, bài nháp hoặc bài mirror có `is_organization_private=false` nếu bài cho phép runtime đó.

Ví dụ tham số gọi `submit_solution`. Thay `ma_bai` và đường dẫn bằng dữ liệu thật.

```json
{
  "code": "ma_bai",
  "source_path": "/duong/dan/solution.cpp",
  "request_key": "2d54f617-f58c-40a6-9efc-e5d53b785570",
  "wait_seconds": 20
}
```

- `request_key` là UUID tùy chọn. Sinh và lưu một UUID mới trước mỗi lượt nộp. Nếu yêu cầu nộp bị mất kết nối trước khi nhận ID, gửi lại cùng UUID, mã bài, nội dung file và token để lấy lại lượt đã tạo nếu có.
- `wait_seconds` mặc định là `20`, nhận từ `0` đến `60`. Dùng `0` nếu bot muốn nhận ID rồi tự kiểm tra kết quả. Lưu `submission_id` ngay khi nhận được.

## Đọc verdict

Nếu `done=false`, gọi `get_submission_result` với mã bài và ID đã lưu. Khi có `poll_error`, lượt nộp đã có ID và bot có thể gọi lại tool đọc kết quả. Tool đọc các lượt nộp qua MCP của cùng tài khoản sở hữu token.

```json
{
  "code": "ma_bai",
  "submission_id": 123456
}
```

Khi `done=true`, trả `result` cho người dùng. `status` là trạng thái xử lý. Chẳng hạn `QU` là đang xếp hàng, `P` là đang xử lý, `G` là đang chấm và `D` là đã chấm xong. `result` là verdict, chẳng hạn `AC`, `WA`, `TLE` hoặc `CE`. Nếu `result` trống khi đã kết thúc, dùng `status` để hiển thị trạng thái cuối.

- Dùng `points` cho điểm bài. Dùng `case_points` và `case_total` để hiển thị điểm test.
- `time` tính theo giây, `memory` theo KiB. `error` có thể chứa thông báo từ judge, chẳng hạn lỗi biên dịch. Các giá trị chưa có có thể là `null`.
- `url` là đường dẫn lượt nộp. Ghép với `CLUEOJ_AUTHORING_URL` để tạo liên kết cho người dùng.

## Đọc theo subtask hoặc từng case

Vẫn dùng `get_submission_result` với quyền `read_submission`. Mặc định `detail="summary"` trả kết quả chung. Để lấy điểm và verdict đã chốt của từng subtask, gửi `detail="subtasks"`.

```json
{
  "code": "ma_bai",
  "submission_id": 123456,
  "detail": "subtasks"
}
```

Mỗi phần tử `subtasks` có `batch_id`, `result`, `points`, `total`, `scoring_type` (`min` hoặc `sum`) và `case_count`. `PAC` biểu thị điểm một phần trong nhóm có các case trả `AC`.

Để đọc từng case, gửi `detail="cases"`. Thêm `batch_id` để lọc theo một subtask, dùng `batch_id=0` để lấy các case đứng riêng, hoặc bỏ trường này để lấy mọi case đã được judge ghi nhận.

```json
{
  "code": "ma_bai",
  "submission_id": 123456,
  "detail": "cases",
  "batch_id": 2,
  "offset": 0,
  "limit": 50
}
```

Mỗi phần tử `cases` có `case_id`, `batch_id`, `status`, `points`, `total`, `time` theo giây và `memory` theo KiB. `SC` là case được judge bỏ qua do chấm ngắt sớm.

Với cả hai danh sách, `limit` mặc định là 100, tối đa 200. Dùng `next_offset` làm `offset` để đọc trang tiếp theo. `next_offset=null` nghĩa là hết danh sách hiện tại, còn `total_count` là số mục sau khi lọc. Case có thể xuất hiện dần khi `done=false`. Subtask chỉ xuất hiện sau khi có điểm đã chốt. Danh sách có thể rỗng nếu judge chỉ trả kết quả chung hoặc nếu quá trình biên dịch lỗi trước khi chạy test.

## Lỗi thường gặp

| Lỗi | Cách xử lý |
|---|---|
| `401 invalid_token` | Kiểm tra token còn hạn và chưa bị thu hồi. |
| `403 scope_required` | Kiểm tra quyền `submit_solution` hoặc `read_submission` tương ứng. |
| `404 not_found` | Kiểm tra mã bài, `submission_id`, cờ `is_organization_private` và tài khoản đã nộp. |
| `400 validation_error` hoặc `413 request_too_large` | Kiểm tra đuôi file, UTF-8, kích thước và runtime bài cho phép. |
| `409 conflict` | Đọc thông báo. Có thể bộ test đang được sửa, bài thuộc contest đang tham gia, tài khoản đang thi offline hoặc UUID đã dùng cho yêu cầu khác. |
| `429 queue_full` hoặc `503 judge_unavailable` | Chờ trước khi thử lại. Giữ nguyên `request_key` cho cùng lượt nộp. |

## HTTP API cho bot gọi trực tiếp

Dùng HTTPS và gửi token qua header `X-ClueOJ-Authoring-Token`. Thay `{code}` và `{submission_id}` trong đường dẫn bằng dữ liệu thật.

| Thao tác | Endpoint | Dữ liệu |
|---|---|---|
| Nộp bài | `POST /api/authoring/v1/problems/{code}/submissions` | Multipart có file `source` và trường tùy chọn `request_key`. HTTP `202` trả ID và trạng thái hiện tại. |
| Đọc kết quả | `GET /api/authoring/v1/problems/{code}/submissions/{submission_id}` | HTTP `200` trả kết quả hiện tại. Các query tùy chọn gồm `detail`, `offset`, `limit` và `batch_id`. |
