# Send metadata requests to Django before the static handler can reject PATCH.
location ~ ^/api/authoring/v1/problems/[^/]+/metadata$ {
    try_files "" @uwsgi;
}
