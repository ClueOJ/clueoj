# Khóa chỉnh sửa test

Khi tạo bài mới, test mặc định mở khóa để tác giả thêm test và Apply. Khi chọn
quản lý test thủ công trong Django admin, bài được tạo ở trạng thái khóa.
Để sửa test của bài đã khóa, bấm **Mở khóa test và hủy các lượt chấm**.
Khi mở khóa, ClueOJ chặn lượt mới và AB
các submission QU/P/G của bài cùng mirror dùng chung bộ test. Submission đã
hoàn tất giữ nguyên kết quả; submission AB không tự được chấm lại.

Tác giả sửa trên form hiện tại. Apply hợp lệ lưu dữ liệu, sinh cấu hình rồi mới
khóa lại và mở chấm. Apply lỗi giữ mở khóa để sửa và thử lại. Đóng tab không
tự mở chấm. Không có model bản nháp, chủ phiên hoặc xử lý hai người sửa cùng bài.

Web và bridge kiểm tra trạng thái bài/root lúc nhận và giao bài. Callback của
lượt bị AB không ghi kết quả mới; dispatch token đang có phân biệt các lượt
chấm lại của cùng submission. Slot judge vẫn được giải phóng khi lượt cũ kết thúc.

Judge dùng chung giữ shared `flock` trong lúc đọc dữ liệu và cleanup. Apply dùng
exclusive lock tại `.locks/problem_<root-id>.lock` trên cùng volume, nên chưa
thể thay file khi worker cũ còn đọc, kể cả lệnh abort bị trễ hoặc bridge restart.
Không dùng cooldown cố định để suy ra worker đã dừng. Các file lock là file thường
cho judge đọc được; không xóa hoặc thay file lock trong lúc vận hành.

Triển khai migration `0253_problem_test_data_lock` cùng code web/worker/bridge và
build lại judge từ source `newjudge` đã cập nhật. Bản thay đổi worker/packet riêng
nằm ở [patch judge](patches/judge-test-data-lock.patch); patch này dành cho source
judge đang dùng metadata batch-scoring trong workspace. Chạy `git apply --check`
trên source judge trước khi áp dụng và build lại image. Judge cũ không giữ shared lock,
vì vậy cần cập nhật các judge cùng dùng volume trước khi sử dụng Unlock. Test
data vẫn mount chỉ đọc trong container judge. Phần phân phối/hash cho judge ở
server khác chưa thuộc thay đổi này.

Giữ các ràng buộc cumulative và quyền hiện có. Mở khóa không vượt qua khóa
cumulative. Update Polygon của bài đã có cũng cần mở khóa; trang GET không tự
tạo ProblemData hoặc sửa metadata archive. Những chỉnh sửa trực tiếp qua SSH
nằm ngoài gate của giao diện. Storage service cần tuân theo cùng khóa file để
restore/evict không ghi xen với Apply; phía OJ loại bài đang mở khóa khỏi tác vụ
eviction. Không có thay đổi API hay giao thức storage trong đợt này.

Transaction DB không rollback file đã ghi. Nếu ghi lỗi giữa Apply, bài tiếp tục
mở khóa; cần sửa hoặc upload lại và Apply thành công trước khi phục vụ. Không
có tự khôi phục nguyên bộ cũ.

Kiểm thử chính: `judge.tests.test_test_data_lock`, `judge.tests.test_bridge`,
`judge.tests.test_bridge_django`, batch submission/concurrency và scoring.

## Số liệu test theo tổ chức

Quản trị viên xem [Test theo tổ chức trên Clue Monitor](https://monitor.clue.edu.vn/#test-data)
bằng tài khoản Monitor. Báo cáo đọc bản đồng bộ đầy đủ gần nhất trên Dell,
kể cả bài riêng tư, bài đang sửa và bài quản lý thủ công. Trang
`/status/storage/` của OJ vẫn dành cho quản trị kho lưu trữ.

Mỗi bài đóng góp
một đơn vị vào số bài của [tổ chức có ID nhỏ nhất](../judge/utils/problem_organization.py)
đang gắn với chính bài đó. Bài không có chủ vào nhóm **Không thuộc tổ chức**.
Chỉ hiện nhóm có bài. Chuyển tổ chức được đồng bộ ngay cả khi chưa Apply lại.

| Trường hợp | Test ở trang chi tiết | Dung lượng tính cho bài |
|---|---|---|
| Bài gốc | Đếm dòng `ProblemTestCase.type='C'` trong DB, kể cả pretest, bỏ hai dấu nhóm `S` và `E` | `ProblemTestDataUsage.size_bytes` của bài |
| Mirror | Dùng bộ của `mirror_of_id`, bỏ qua dòng test cũ trên mirror | 0 byte |
| Virtual Judge đang bật | Hiện `—`, bỏ qua khi cộng test | 0 byte |
| Bộ gốc đã ghi 0 byte | 0, áp dụng cả cho mirror | 0 byte |
| Bộ gốc thiếu bản ghi dung lượng | Vẫn đếm được nếu có dòng `C` | Hiện `—` trên bài gốc và cộng một vào số bộ thiếu dung lượng |

Virtual Judge căn cứ vào `external_problem.is_active`. Khi tắt, áp dụng lại
quy tắc bài gốc hoặc mirror. Nếu không có dòng `C` và dung lượng gốc khác 0
hoặc chưa biết, số test chi tiết là `—`. Chỉ cộng giá trị đã biết vào tổng.
Mỗi cặp (ID tổ chức, ID bài gốc) đóng góp số test một lần. Khi tính số test
duy nhất toàn site, chỉ dùng ID bài gốc. Ví dụ một bộ 31 test, 10 GiB được
chia sẻ với một tổ chức khác qua mirror sẽ cho mỗi tổ chức 31 test, toàn site
31 test và chỉ tổ chức của bài gốc có thêm 10 GiB.

OJ lưu `ProblemTestDataUsage` cho bài gốc. [Dung lượng khi Apply](../judge/utils/problem_test_data_usage.py) gồm `init.yml`,
ZIP, generator và các tệp checker, grader, header theo cấu hình đang dùng.
Mỗi đường dẫn chỉ cộng một lần. Các tệp cũ ngoài cấu hình và số byte chiếm
trên đĩa hay R2 không tham gia phép tính. Apply rỗng ghi 0 byte ngay cả khi
ZIP còn đó. Apply lỗi và rollback giữ số liệu trước đó.

Sau khi migrate, chạy [lệnh](../judge/management/commands/backfill_problem_test_data_usage.py)
`python manage.py backfill_problem_test_data_usage` để
điền dung lượng còn thiếu từ manifest của ClueOJ hoặc file local. Thêm
`--problem <mã_bài>` để chạy cho một bài. Có thể chạy lại lệnh sau khi bổ sung
file. Các bài đang chỉnh sửa, thiếu dữ liệu hoặc quản lý test thủ công có thể
hiện là chưa có số liệu. Xem [kiểm thử Apply và backfill](../judge/tests/test_test_data_lock.py).

## Kiểm tra khóa khi chấm đồng thời

Test concurrency dùng MariaDB riêng. Kịch bản E2E chạy judge thật gồm bài dài + bài
trong queue → Unlock → cả hai AB → thay test → Apply → lượt mới AC, slot được dùng
lại và các submission AB giữ nguyên AB.
