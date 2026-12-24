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

## Retired OJ statistics endpoints

Add the following line at server scope in each ClueOJ virtual host that forwards
requests to Django, including any host-specific configuration outside Git.
Place it alongside the authoring metadata include, outside `location @icons`.

```nginx
include /etc/nginx/conf.d/clueoj-retired-oj-stats.inc;
```

The four exact matches return 404 before a stale bookmark or an open tab can
reach Django's session, flatpage or redirect middleware. Other status pages
and contest charts continue to use their normal routes.

Run `nginx -t` in the Nginx container before reloading. After the reload, test
GET and POST on `/status/oj/` and `/stats/data/all/`, with and without trailing
slashes and query strings. For HTTPS requests, expect 404 with no
upstream address or upstream status in the access log. Verify that `/status/`
still lists judges. Keep any existing HTTP-to-HTTPS redirects in place.

## Recursive issue links on the login and ticket pages

In each ClueOJ virtual host that uses `@uwsgi`, add this include at server
scope alongside the metadata include. If the host already includes this file,
update it in place. Merge any existing exact locations for `/accounts/login/`
or `/tickets/new` with the corresponding guards. Preserve the host's HTTPS
checks, rate limits and upstream settings.

```nginx
include /etc/nginx/conf.d/clueoj-issue-login.inc;
```

Old links with a second ticket nested through an OJ login page can exceed
the uWSGI request limit before Django receives them. The guards return a
302 for recognized GET and HEAD requests on the listed OJ domains.

| Entry point | Fixed destination |
| --- | --- |
| `/accounts/login/` with a nested ticket in `next` | `/accounts/login/?next=/tickets/new` |
| `/tickets/new` with a login leading back to another ticket in `issue_url` | `/tickets/new` |

The clean form lets users enter the issue URL manually. Django still handles
authentication. POST requests, single ticket links and ticket queries with
extra or duplicate parameters continue to the application.

Run `python3 nginx/tests/test_issue_login.py` from the repository root on
a machine with Nginx installed. Run `nginx -t` in the container before
reloading. Check both entry points for the exact relative destination,
`Cache-Control: private, no-store`, `Referrer-Policy: no-referrer` and an empty
upstream address. Follow the redirects to the login page or the clean form.
Also check ordinary login, a single report link and a problem ticket.
