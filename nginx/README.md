# Nginx cho API soạn bài

`nginx.conf` nạp [rule metadata](conf.d/clueoj-authoring-metadata.inc) để chuyển
`PATCH /api/authoring/v1/problems/<code>/metadata` tới `@uwsgi`. Luồng qua
`@icons` trả `405` trước khi Django nhận được `PATCH`.

Nếu production giữ cấu hình virtual host riêng, thêm dòng sau trong mỗi khối
`server` phục vụ ClueOJ có `location @uwsgi`. Nếu virtual host đã có block
`location` cho chính endpoint này, thay block đó bằng dòng `include`.

```nginx
include /etc/nginx/conf.d/clueoj-authoring-metadata.inc;
```

Docker Compose mount thư mục `nginx/conf.d` vào `/etc/nginx/conf.d`. Rule dùng
lại `@uwsgi` của từng virtual host, bao gồm kiểm tra HTTPS hiện có ở production.

Sau khi cập nhật, kiểm tra cấu hình rồi nạp lại Nginx.

```sh
docker compose exec -T nginx nginx -t && docker compose exec -T nginx nginx -s reload
```

Gửi `PATCH` ẩn danh để kiểm tra routing mà không cần tạo bài hay cấp token.
Thực hiện trên từng tên miền phục vụ ClueOJ khi cập nhật cấu hình riêng.

```sh
curl -sS -i -X PATCH https://oj.clue.edu.vn/api/authoring/v1/problems/mcp_route_check/metadata
curl -sS -i -X PATCH http://oj.clue.edu.vn/api/authoring/v1/problems/mcp_route_check/metadata
```

Qua HTTPS, Django trả `401` với mã JSON `invalid_token`. Qua HTTP, Nginx
production trả `403`.
