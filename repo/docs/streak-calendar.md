# Trả 404 sớm cho lịch streak

`judge.streak_calendar.StreakCalendarMiddleware` chạy sau `ShortCircuitMiddleware`
và trước `CommonMiddleware`. Mặc định `STREAK_CALENDAR_EARLY_404 = {}`, Django
bỏ qua middleware khi tạo chuỗi xử lý.

## Phạm vi

Chỉ xử lý GET hoặc HEAD qua HTTPS trên host OJ đã bật, không có Cookie
hay Authorization. `REQUEST_URI` gốc phải khớp đường dẫn ASCII đơn giản
`/user/<user>/streaks` hoặc `/user/<user>/streaks/` và query có đúng
`day=YYYY-MM-DD` và `year=YYYY` theo một trong hai thứ tự. Ngày phải có
thật, thuộc năm đã chọn từ 1971, trước giới hạn và trước mốc theo dõi.

View lấy ngày đầu từ `StreakEpoch(pk=1)` theo giờ Việt Nam và lưu trong
cache của tiến trình 300 giây. Middleware chỉ đọc cache này. Khi cache
lạnh hoặc cấu hình lệch, yêu cầu đi tiếp, gồm cả 301 thêm dấu `/` nếu
thiếu. Khi đủ điều kiện, cả hai dạng đường dẫn nhận trực tiếp 404 của
lịch theo ngôn ngữ Django, có `private, no-store`. HEAD giữ độ dài GET.

## Bật theo nhóm

Đối chiếu mốc, `STREAKS_ENABLED`, `APPEND_SLASH`, thứ tự middleware và
ánh xạ host trong môi trường đích. Với ngày đầu 30/10/2026, đặt trong
`dmoj/local_settings.py` để thử các năm 1971–2025 trên một host.

```python
STREAK_CALENDAR_EARLY_404 = {'oj.clue.edu.vn': '2026-01-01'}
```

Ngày giới hạn là ngày đầu tiên **vẫn đi tiếp**. Chỉ chấp nhận ngày 01/01
của năm có mốc hoặc chính ngày mốc. Sau khi kiểm tra lưu lượng thật và
các ca đối chứng, đổi thành `'2026-10-30'` trên host đầu, rồi mới xét
thêm host khác. Khi Nginx chuyển `clue.id.vn` thành `oj.clue.id.vn` trước
Django, cấu hình dưới đây áp dụng cho cả hai tên miền này.

```python
STREAK_CALENDAR_EARLY_404 = {
    'oj.clue.edu.vn': '2026-10-30',
    'oj.clue.id.vn': '2026-10-30',
}
```

Nạp lại riêng uWSGI của site sau khi đổi cờ. Không bật thêm bộ lọc Nginx.
Kiểm tra qua loopback và đường công khai. Thử ngay trước, đúng và sau
mốc, hai dạng dấu `/`, ngôn ngữ có trọng số, người dùng có phiên,
host tổ chức, login và ticket. Với tài khoản và API dùng dữ liệu local.

Nếu cần đo cache, bật tạm mức INFO riêng cho logger
`judge.streak_calendar` với formatter chỉ ghi message và tắt propagation.
Thông điệp chỉ gồm mã host, `cold` / `mismatch` / `warm`, nhóm năm và
dạng dấu `/`. Tắt sau đo. So CPU và p95 trên cả lịch hợp lệ lẫn URL khác.

## Quay lui

Đặt `STREAK_CALENDAR_EARLY_404 = {}`, nạp lại uWSGI và xác nhận URL cũ
thiếu dấu `/` nhận 301, đích thêm dấu trả 404 còn lịch ngày mốc vẫn hợp lệ.
Tắt trước khi thay đổi mốc và chờ cache nhất quán trước khi bật lại.
Không có migration hay thao tác xóa cache dùng chung.
