# Old tabs can still submit date ranges. Return before the Django fallback.
location = /status/oj       { return 404; }
location = /status/oj/      { return 404; }
location = /stats/data/all  { return 404; }
location = /stats/data/all/ { return 404; }
