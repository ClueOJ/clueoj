# Luồng dữ liệu contest v1

**Mặc định tắt.** Một tiến trình trên VDS gửi dữ liệu của contest đã chọn đến các đích HTTPS. Mỗi bên nhận tự tính bảng xếp hạng theo luật riêng.

[Danh mục đích](contest-export.example.json) · [Cấu hình admin](../judge/admin/interface.py) · [Nguồn dữ liệu](../judge/contest_export/source.py) · [Bộ gửi](../judge/contest_export/sender.py) · [Lệnh kiểm tra](../judge/management/commands/check_contest_export.py) · [Kiểm thử](../judge/tests/test_contest_export.py)

## 1. Điều khiển từ VDS

**Một contest tại một thời điểm, nhiều đích đồng thời.** Tại Django Admin → **Nội dung và liên kết** → **Gửi dữ liệu contest**, có công tắc mặc định tắt, một ô nhập mã contest và danh sách đích có thể chọn nhiều. Dùng [SiteContentSettings](../judge/models/interface.py#L46) có ràng buộc một dòng và [trang quản trị hiện có](../judge/admin/interface.py#L111). Khi bật phải có đúng một contest và ít nhất một đích hợp lệ. Không tự tắt khi contest kết thúc. Tiếp tục gửi cả rejudge sau giờ thi đến khi admin tắt hoặc đổi contest.

- Trên VDS, giữ danh mục tên đích → URL HTTPS và tên biến môi trường chứa token. Admin chọn đích theo tên. Không hiển thị token trên giao diện. Đích Dell dùng `https://contest-feed.clue.edu.vn/v1/events` qua các kỳ. Tách hostname nhận dữ liệu khỏi trang người xem.
- Lưu thay đổi trong một giao dịch, cập nhật phiên cấu hình khi đổi contest hoặc bật lại. Trước mỗi lần gửi và thử lại, kiểm tra phiên còn hiệu lực. Khi tắt hoặc đổi contest, chấm dứt gửi mới, heartbeat và thử lại của phiên cũ trước khi phát phiên mới. Không chuyển hàng chờ giữa contest hoặc đích. Gói đã rời VDS vẫn có thể đến muộn, máy nhận phải loại phiên cũ.
- Thu thập một lần cho một contest. Mỗi đích có khóa, `stream_id`, số thứ tự, ACK, hàng chờ và cơ chế thử lại độc lập. Đích chậm không chặn đích khác. Thêm đích giữa kỳ chỉ khởi tạo đầy đủ cho đích mới. Bỏ đích chỉ dừng tuyến tương ứng. Đổi URL hoặc khóa tạo phiên mới cho đích đó. Không tự chuyển hướng HTTP.
- Dell chỉ xác nhận mã đã chọn và yêu cầu đồng bộ lại. Admin Dell quản lý các bảng phụ, không được cấp quyền xuất hay chỉnh URL gửi trên VDS.

### Cấu hình và chạy bộ gửi

1. Chạy migration `judge.0296_contest_export` trước khi nạp web mới. Bảng cấu hình trang chủ dùng chung các trường này. Đặt tệp JSON ngoài Git, đọc được từ tiến trình site, không đặt trong thư mục public. Đặt `CONTEST_EXPORT_CONFIG` bằng đường dẫn tuyệt đối trong container. Không khai báo contest hay cờ bật trong JSON.

```json
{
  "version": 1,
  "destinations": {
    "dell": {"url": "https://contest-feed.clue.edu.vn/v1/events", "token_env": "CONTEST_EXPORT_DELL_TOKEN"},
    "lab": {"url": "https://lab.example.org/v1/events", "token_env": "CONTEST_EXPORT_LAB_TOKEN"}
  }
}
```

2. Mỗi đích có một token riêng do người vận hành cấp, cùng giá trị ở máy nhận và tiến trình gửi. Đặt biến tương ứng cho web quản trị để kiểm tra khi bật. Để kích hoạt thông báo ID sau commit, các tiến trình ghi kết quả (site, bridged, Celery) phải có `CONTEST_EXPORT_CONFIG` và dùng chung Redis của cache mặc định. Hook không đọc token. Nạp lại các dịch vụ có mã hoặc biến môi trường thay đổi theo quy trình triển khai OJ. Chờ hàng đợi trống trước khi nạp lại bridge.
3. Khởi chạy đúng một `python3 manage.py run_contest_export` trong container site, dùng tiến trình giám sát tự chạy lại nếu mất kết nối MariaDB. Lệnh giữ khóa MariaDB theo kết nối. Khi chưa chọn contest, lệnh chỉ kiểm tra cấu hình mỗi giây. Chạy `python3 manage.py check_contest_export clue_contest09` để xem tuyến hiện chọn, không gửi gói, không in khóa. `--config` trên lệnh kiểm tra chỉ thử danh mục khác.
4. Trên VDS dùng tài khoản superuser tại `/admin/judge/sitecontentsettings/1/change/`, nhập **Mã contest** (ví dụ `clue_contest09`), chọn đích nhận, bật và lưu. Khi lưu, hệ thống kiểm tra mã tồn tại. Nếu mã sai, cấu hình đang chạy được giữ nguyên. Khi Dell nhận `hello` đầu tiên, kiểm tra mã đang chờ rồi xác nhận trong admin Dell. Bộ gửi tự thử lại đến khi mã được gắn. Việc cho phép công khai là thao tác riêng ở máy nhận. Thêm một đích mới giữ nguyên phiên của các đích đang chạy.
5. Theo dõi cảnh báo gửi lại và thời điểm nhận ở từng đích. Khi có đích bị sự cố, có thể bỏ riêng đích đó. Khi cần tắt hết, bỏ chọn công tắc rồi lưu. Kiểm tra lệnh trả `enabled=false` trước khi dừng hẳn tiến trình gửi.
6. Khi thay tệp danh mục, thay nguyên tử. Đổi token trong môi trường cần nạp lại tiến trình tương ứng. Khi kết thúc sử dụng, tắt trên admin trước, không xóa khóa trước khi đã ngừng gửi. Không chuyển tiếp từ tên miền khán giả tới cổng nhận.

## 2. Một hợp đồng cho mọi luật

VDS xuất các sự kiện dữ liệu gốc của contest. Dell lưu trạng thái theo ID, rồi chạy hàm riêng của từng kỳ trên cùng bản dữ liệu. Một hoặc nhiều bảng có thể dùng lại toàn bộ lượt nộp, kể cả lượt chưa đạt điểm, lượt sau AC, CE, IE và AB. Khi có kết quả chấm lại, kết quả mới thay thế kết quả cũ theo cùng ID. Không loại lượt theo luật ICPC ở nguồn. Không đưa tên tab, nhóm bài, bộ lọc username, công thức phạt hoặc thứ hạng đã tính vào giao thức.

Mỗi POST dùng JSON UTF-8, TLS và `Authorization: Bearer <token>`. Bên nhận kiểm tra khóa, mã và phiên trước khi ghi. Dùng cùng định dạng bản ghi cho dữ liệu ban đầu và các cập nhật. Ví dụ một gói khi đã đồng bộ danh sách bài và thí sinh.

```json
{
  "schema": "clueoj.contest.v1",
  "contest_key": "demo",
  "stream_id": "8165b1d3-b1f1-432a-9c03-b0fec5247a55",
  "seq": 7,
  "sent_at": "2026-12-28T13:16:07.001200Z",
  "type": "delta",
  "records": [
    {
      "entity": "submission", "op": "upsert", "id": 501,
      "data": {
        "participation_id": 42, "contest_problem_id": 11,
        "submitted_at": "2026-12-28T13:15:59.999000Z",
        "judged_at": "2026-12-28T13:16:06.090000Z", "rejudged_at": null,
        "language": "CPP17", "status": "D", "result": "WA",
        "contest_points": 0.6, "case_points": 60, "case_total": 100,
        "runtime_seconds": 0.12, "memory_kib": 4096, "is_pretest": false,
        "batch_source": "finalized",
        "batches": [
          {"id": 1, "mode": "min", "verdict": "AC", "points": 60, "total": 60},
          {"id": 2, "mode": "sum", "verdict": "WA", "points": 0, "total": 40}
        ]
      }
    }
  ]
}
```

### Dữ liệu bắt buộc trong bản ghi thay thế

Khóa `(contest_key, entity, id)` dùng ID nội bộ ổn định, không dùng số thứ tự mảng. Thời điểm UTC ISO 8601 giữ microsecond. Hai trường judged_at và rejudged_at lấy từ Submission.judged_date và rejudged_date. Bridge có thể ghi judged_date khi bắt đầu chấm. Không dùng các mốc này làm thời điểm chốt kết quả hoặc số thứ tự. Điểm và thời gian giữ độ chính xác nguồn. Giá trị chưa biết là `null`, không ép về 0. Trường điểm contest là điểm đã quy đổi cho từng lượt, độc lập điểm luyện tập.

| Entity | ID nguồn | Các trường trong data |
|---|---|---|
| `contest` | Contest.pk | `name, start_at, end_at, time_limit_seconds, format_name, format_config, points_precision, frozen_last_minutes, scoreboard_visibility, publish_not_before, show_number_of_submission, run_pretests_only, has_hidden_subtasks, offline_mode`. Config gồm mặc định hiệu lực của format, chỉ các tham số tính điểm. |
| `problem` | ContestProblem.pk | `order, label, code, points, contest_partial, problem_partial, is_pretested, max_submissions, hidden_batches`. Nhãn đã được OJ giải quyết. Trường `code` dùng cho liên kết bài và lượt nộp như bảng gốc khi được phép hiển thị. Bên nhận vẫn đọc được gói cũ thiếu trường này. 0 không phải subtask ẩn. |
| `participation` | ContestParticipation.pk | `profile_id, username, display_name, rating_css_class, virtual, pre_registered, start_at, end_at, is_disqualified`. Giờ bắt đầu và kết thúc hiệu lực, không chuyển giá trị đăng ký trước năm 1970 thành giờ bắt đầu thi. |
| `submission` | Submission.pk | Toàn bộ trường trong ví dụ. Điểm lấy từ ContestSubmission.points. Giữ thời điểm nộp gốc qua mọi lần rejudge. Khi không còn kết quả hợp lệ phải thay cả điểm và danh sách batch. |

- Phạm vi v1 là các lượt tham gia chính thức LIVE và mọi ContestSubmission của các lượt đó, gồm cả bài OJ chưa công khai. Không đẩy spectator, virtual, lượt luyện tập, nội dung đề, source, thông tin đăng nhập, địa chỉ liên hệ, tổ chức ẩn, feedback, dữ liệu test hay log. API công khai của Dell chỉ trả kết quả được phép hiển thị. Quyền nhận dữ liệu khác quyền công khai.
- `rating_css_class` lấy từ [Profile.css_class](../judge/models/profile.py#L515) như [link_user](../judge/jinja2/reference.py#L150). Đồng bộ một lần cho mỗi thí sinh khi khởi tạo hoặc khi tham gia muộn. Dell giữ lớp màu trong suốt phiên. Không cần gửi số rating, trường học, danh sách tổ chức hay badge.
- Mỗi subtask có `points`, `total`, `mode` và `verdict`. Dùng [quy tắc hiển thị của OJ](../judge/views/submission.py#L201), lấy verdict khác AC đầu tiên theo thứ tự case, tất cả AC thì AC. Với batch 0 hoặc thiếu dữ liệu, dùng null. VDS tổng hợp trước khi gửi, không truyền verdict, thời gian hay bộ nhớ từng testcase. Không suy ra verdict từ điểm. Rejudge thay toàn bộ kết quả hiện hành, không cần lịch sử từng lần chấm.
- Với **mọi** contest, gửi các [batch đã chốt](../judge/models/submission.py#L534) theo từng lượt. `batch_source=finalized` dùng SubmissionBatchResult, giữ cả số 0 đại diện nhóm case lẻ. Với dữ liệu cũ chưa có kết quả batch và `batch_scoring IS NULL`, dùng `legacy_sum` theo [cách OJ tổng hợp lịch sử](../judge/contest_format/batch_results.py), chỉ cộng trong cùng lượt và batch. Không dùng SUM thay MIN cho dữ liệu mới. Phân biệt `none` (không áp dụng) và `unavailable` (thiếu dữ liệu). Không biến thiếu thông tin thành điểm 0. Nếu luật cần dữ liệu bị thiếu, báo admin và hoãn công khai bảng bị ảnh hưởng.
- Đủ dữ liệu để Dell xét ICPC, điểm cao nhất, lượt cuối, thưởng theo giờ, giới hạn số lượt, phạt riêng hoặc ghép điểm từng batch. Điểm tốt nhất từng batch có thể đến từ nhiều lượt nộp. Không thể khôi phục kết quả từng testcase, lịch sử mọi lần chấm trước khi kết nối hoặc dữ liệu mà OJ không lưu. Luật cần thêm dữ liệu sẽ mở rộng trường chung, không tạo endpoint cho từng luật.

## 3. Đồng bộ và chạy lại

1. VDS POST `hello` với `stream_id=null`, `seq=0` và mã được phép. Dell kiểm tra mã đã gắn, cấp ID ngẫu nhiên và trả `{"stream_id":"…","seq":0}`. Khi nhận HTTP 409 bộ gửi bắt tay lại. Các lỗi khác giữ nguyên nội dung chưa ACK, chờ 1, 2, 4, 8 rồi tối đa 15 giây để thử lại. Cố định `stream_id` duy nhất cho phiên. Theo dõi ID đổi trước khi chụp bản đầu. Tách hàng đợi đang gửi và đang chờ. Một gói chưa có xác nhận mỗi phiên.
2. `snapshot.begin` bắt đầu seq 1, tiếp theo là `snapshot.chunk` chứa contest, bài, participation rồi submission. `snapshot.end` mang số bản ghi từng loại để kiểm tra liên kết và số lượng. Gửi tiếp delta phát sinh trong khi chụp và `ready`. Khi nhận ready, Dell thay bản cũ bằng vùng tạm đã kiểm tra. Mất kết nối giữa chừng vẫn hiển thị bản đầy đủ gần nhất.
3. `delta` chứa một hoặc nhiều upsert đầy đủ hoặc `{"entity":"submission","op":"delete","id":501}`. Thay cả danh sách batch trong một giao dịch. Mọi xóa, đổi tham gia, đổi bài hoặc đổi điểm phải thông báo được. Nếu không thể đảm bảo đầy đủ, đồng bộ lại. Không suy ra xóa từ sự vắng mặt trong delta.
4. Thứ tự gói dùng `seq` tăng liên tục kể cả heartbeat. Dell ghi dữ liệu và seq trong cùng giao dịch, trả `{"stream_id":"…","seq":7}` sau commit. Gửi lại đúng gói khi mất ACK. Không áp dụng lại gói trùng, không chấp nhận khoảng trống, phiên cũ hoặc sai contest. Khi không gửi bù được, khởi tạo lại bằng phiên mới có xác nhận. Mỗi lần đồng bộ lại tránh trộn hai phiên.
5. Ghi nhận thay đổi lúc nộp và sau kết quả đã commit, bao gồm rejudge. Có thể gộp nhiều thay đổi cùng ID thành trạng thái mới nhất. Khi đang chấm lại giữ riêng bản đã chốt trước đó nếu có. Nếu bản đầu gặp rejudge đang chạy, chờ kết quả thay thế trước khi xác nhận bảng đầy đủ. Dùng thời điểm nộp, không dùng thời điểm nhận. Phiên bản gói xử lý việc đến trễ, không dùng ID lớn nhất để phát hiện rejudge.
6. Dell được phép tính lại cả bảng sau mỗi lô. Chỉ phát một bản giao diện khi dữ liệu nhất quán. VDS không cần biết có bao nhiêu bảng hoặc người xem. Muốn thử luật mới thì chạy lại trên bản Dell đang giữ.
7. Thêm trường tùy chọn không đổi phiên bản. Khi đổi đơn vị, ý nghĩa, khóa hoặc xóa trường, nâng phiên bản. Từ chối phiên bản không hỗ trợ trước khi nhận dữ liệu.

### Vận hành và giới hạn

- Khi bật, kiểm tra thay đổi theo nhịp 250 ms. Sau commit, các hook chỉ đánh dấu ID trong Redis với thời gian chờ ngắn. Đọc và đối chiếu SQL theo lô, dùng một bản dữ liệu chung cho mọi đích. Cứ 120 giây đọc lại nguồn đầy đủ để tìm thay đổi bị bỏ sót, chỉ gửi phần lệch. Khi mất Redis và khi tiến trình chạy lại, lấy lại trạng thái từ DB. Thời gian đồng bộ có thể dài hơn khi hook lỗi hoặc thay đổi đi qua lệnh ghi không phát tín hiệu.
- Mỗi gói tối đa 200 bản ghi. Bộ gửi chia nhỏ các lô lớn theo dung lượng. Bộ nhận giới hạn 4 MiB mỗi yêu cầu, nên một bản ghi riêng lẻ phải vừa giới hạn. Heartbeat mỗi 10 giây khi rảnh. Sau 30 giây mất liên lạc, máy nhận đánh dấu dữ liệu cũ và giữ nguyên bản đã hoàn tất.
- Hàng chờ mỗi đích thuộc bộ nhớ tiến trình gửi. Khi mất tiến trình, khôi phục bằng ảnh chụp mới. Đây là đồng bộ trạng thái hiện hành. Không đảm bảo lưu lịch sử mọi trạng thái trung gian của một lượt nộp. Gói gửi lại sau mất ACK chỉ được chấp nhận khi khớp byte với gói gần nhất đã commit.
