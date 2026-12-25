#!/usr/bin/env python3
"""The `gh` the two-Factory test puts on PATH: `gh auth token` and `gh api`, sent to
the stand-in server at $STANDIN_URL as the login of $STANDIN_GITHUB_TOKEN.

It prints and exits as gh does. A command or flag it does not know is reported to
the server, which fails the test, and exits 2.
"""

import http.client
import json
import os
import re
import sys


def request(method, path, body=None, headers=()):
    host = os.environ["STANDIN_URL"].removeprefix("http://")
    connection = http.client.HTTPConnection(host, timeout=30)
    sent = {"Authorization": f"token {os.environ['STANDIN_GITHUB_TOKEN']}", **dict(headers)}
    connection.request(method, "/" + path.lstrip("/"), body, sent)
    response = connection.getresponse()
    return response, response.read().decode()


def refuse(argv):
    request("POST", "standin/unsupported", json.dumps({"what": f"gh {' '.join(argv)[:300]}"}))
    print(f"stand-in gh: unsupported {argv}", file=sys.stderr)
    return 2


def typed(value):
    if value in ("true", "false", "null"):
        return {"true": True, "false": False, "null": None}[value]
    return int(value) if re.fullmatch(r"-?[0-9]+", value) else value


def api(argv):
    method, endpoint, include, paginate, headers = None, None, False, False, {}
    fields = {}
    rest = iter(argv)
    for arg in rest:
        if arg in ("-X", "--method"):
            method = next(rest)
        elif arg in ("-H", "--header"):
            name, _, value = next(rest).partition(":")
            headers[name.strip()] = value.strip()
        elif arg == "--cache":
            next(rest)
        elif arg in ("-i", "--include"):
            include = True
        elif arg == "--paginate":
            paginate = True
        elif arg in ("-f", "--raw-field", "-F", "--field"):
            key, _, value = next(rest).partition("=")
            parsed = typed(value) if arg in ("-F", "--field") else value
            if key.endswith("[]"):
                fields.setdefault(key[:-2], []).append(parsed)
            else:
                fields[key] = parsed
        elif arg.startswith("-") or endpoint is not None:
            return refuse(["api", *argv])
        else:
            endpoint = arg
    if endpoint is None:
        return refuse(["api", *argv])
    method = method or ("POST" if fields else "GET")
    body = None
    if endpoint == "graphql":
        query = fields.pop("query", "")
        body = json.dumps({"query": query, "variables": fields})
    elif fields and method == "GET":
        from urllib.parse import urlencode

        endpoint += ("&" if "?" in endpoint else "?") + urlencode(fields)
    elif fields:
        body = json.dumps(fields)
    while True:
        response, text = request(method, endpoint, body, headers)
        if include:
            shown = "".join(f"{name}: {value}\r\n" for name, value in response.getheaders())
            sys.stdout.write(f"HTTP/2.0 {response.status} {response.reason}\n{shown}\r\n")
        sys.stdout.write(text)
        if response.status >= 300:
            message = json.loads(text).get("message", "") if text.startswith("{") else ""
            print(f"gh: {message} (HTTP {response.status})", file=sys.stderr)
            return 1
        if endpoint == "graphql" and json.loads(text).get("errors"):
            print("gh: " + "\n".join(e["message"] for e in json.loads(text)["errors"]), file=sys.stderr)
            return 1
        following = re.search(r'<https://api\.github\.com/([^>]+)>; rel="next"', response.getheader("Link") or "")
        if not paginate or following is None:
            return 0
        endpoint = following.group(1)


def main(argv):
    if argv[:2] == ["auth", "token"]:
        print(os.environ["STANDIN_GITHUB_TOKEN"])
        return 0
    if argv[:1] == ["api"]:
        return api(argv[1:])
    return refuse(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
