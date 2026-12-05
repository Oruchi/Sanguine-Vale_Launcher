"""Copy verified blocks between GitHub Releases and finalize a draft."""

import hashlib
import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https":
            raise ValueError("Release downloads must use HTTPS.")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and target.netloc != urlsplit(req.full_url).netloc:
            redirected.remove_header("Authorization")
        return redirected


def manifest_blocks(manifest):
    blocks = {}
    for file in manifest["files"]:
        for block in file["blocks"]:
            sha = block["sha256"]
            size = block["bytes"]
            if not re.fullmatch(r"[a-f0-9]{64}", sha) or not 0 < size <= 512 * 1024**2:
                raise ValueError("Invalid block in release manifest.")
            name = f"data-{sha}.bin"
            if blocks.setdefault(name, (size, f"sha256:{sha}"))[0] != size:
                raise ValueError(f"Inconsistent sizes for {name}.")
    if not 0 < len(blocks) <= 998:
        raise ValueError("Invalid number of blocks in release manifest.")
    return blocks


def verified(asset, expected):
    return asset is not None and asset["state"] == "uploaded" and (
        asset["size"], asset.get("digest")
    ) == expected


def main():
    base_tag = os.environ["BASE_TAG"]
    if not re.fullmatch(f"playtest-v{VERSION}", base_tag):
        raise ValueError("Invalid source playtest tag.")
    release_id = int(os.environ["RELEASE_ID"])
    api = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}"
    headers = {
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        "User-Agent": "SanguineValePlaytest",
        "Accept": "application/vnd.github+json",
    }
    opener = build_opener(ReleaseRedirect())

    def request(url, *, method="GET", data=None, **extra_headers):
        req = Request(url, data=data, headers=headers | extra_headers, method=method)
        return opener.open(req, timeout=180)

    def api_json(path, *, method="GET", payload=None):
        options = {} if payload is None else {
            "data": json.dumps(payload).encode("utf-8"), "Content-Type": "application/json",
        }
        with request(api + path, method=method, **options) as response:
            return json.load(response)

    def assets_for(release):
        assets = {}
        for page in range(1, 11):
            batch = api_json(f"/releases/{release}/assets?per_page=100&page={page}")
            assets.update((asset["name"], asset) for asset in batch)
            if len(batch) < 100:
                break
        return assets

    def download(asset):
        return request(f"{api}/releases/assets/{asset['id']}", Accept="application/octet-stream")

    repository = api_json("")
    if not repository["private"] and repository["full_name"].casefold() != "oruchi/sanguine-vale_launcher":
        raise ValueError("Choose the Sanguine Vale public distribution repository.")
    base = api_json(f"/releases/tags/{base_tag}")
    draft = api_json(f"/releases/{release_id}")
    if base["draft"] or not draft["draft"] or base["id"] == draft["id"]:
        raise ValueError("Expected a published source and a separate destination draft.")
    target = assets_for(release_id)
    for name in ("playtest-manifest.json", "SanguineValePlaytest.exe"):
        if target[name]["state"] != "uploaded" or not target[name].get("digest"):
            raise ValueError(f"Missing verified draft asset {name}.")
    with download(target["playtest-manifest.json"]) as response:
        manifest = json.load(response)
    version = manifest["version"]
    if not re.fullmatch(VERSION, version) or draft["tag_name"] != f"playtest-v{version}":
        raise ValueError("Draft tag must match the playtest manifest version.")

    blocks = manifest_blocks(manifest)
    source = assets_for(base["id"])
    missing = {name: expected for name, expected in blocks.items() if name not in target}
    for name, expected in blocks.items():
        available = source.get(name) if name in missing else target.get(name)
        if not verified(available, expected):
            raise ValueError(f"Missing verified block {name}.")
    upload_url = draft["upload_url"].split("{")[0]
    if (urlsplit(upload_url).scheme, urlsplit(upload_url).netloc) != ("https", "uploads.github.com"):
        raise ValueError("Unexpected GitHub Release upload host.")

    def copy_block(entry):
        name, expected = entry
        digest = hashlib.sha256()
        with tempfile.TemporaryFile() as file:
            with download(source[name]) as response:
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    file.write(chunk)
                    digest.update(chunk)
            if (file.tell(), f"sha256:{digest.hexdigest()}") != expected:
                raise ValueError(f"Downloaded block failed verification: {name}.")
            file.seek(0)
            upload = f"{upload_url}?{urlencode({'name': name})}"
            with request(upload, method="POST", data=file, **{
                "Content-Type": "application/octet-stream", "Content-Length": str(expected[0]),
            }) as response:
                result = json.load(response)
        if not verified(result, expected):
            raise ValueError(f"Uploaded block failed verification: {name}.")
        return name

    print(f"Reusing {len(missing)} verified blocks from {base_tag}.", flush=True)
    with ThreadPoolExecutor(max_workers=3) as workers:
        for name in workers.map(copy_block, missing.items()):
            print(f"Copied {name}", flush=True)

    target = assets_for(release_id)
    for name, expected in blocks.items():
        if not verified(target.get(name), expected):
            raise ValueError(f"Draft is missing {name}.")
    published = api_json(f"/releases/{release_id}", method="PATCH", payload={
        "tag_name": draft["tag_name"], "target_commitish": draft["target_commitish"],
        "draft": False, "prerelease": True, "make_latest": "false",
    })
    print(published["html_url"], flush=True)


if __name__ == "__main__":
    main()
