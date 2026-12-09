#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""KuAi 一键发布更新工具  (publish_update.py)
================================================

【为什么做这个】
以前发新版要手动去 GitHub 建 Release、把 exe 拖进去、再改 version.json 并 push，
步骤又多又容易漏。这个工具把"发布更新"变成一件事：

    1) 用文件框选安装包 exe
    2) 填新版本号（如 1.2.0）+ 更新说明
    3) 点「发布更新」

工具会自动：
    A. 调用 GitHub API 创建 Release（标签 vX.Y.Z）并上传 exe
    B. 重写 version.json（version / url / notes / mandatory）
    C. git add + commit + push 到官网仓库

软件内的「检查更新」随后就能检测到新版并一键升级。

【使用前准备：拿一个 GitHub 个人令牌(PAT)】
1. 打开 https://github.com/settings/personal-access-tokens?type=beta
2. 点「Generate new token」（细粒度 fine-grained）
3. Repository access 选 Only select repositories → 选 yichenzi016-spec/KuAi
4. Permissions 加 Contents: Read and write
5. 生成后复制那一长串，第一次打开本工具时粘贴进去
   （token 只存到 ~/.workbuddy/publish_token，仓库外的本地文件，绝不进 git）

【怎么跑】
    python publish_update.py
有图形界面就点；没有（服务器/无桌面）就走命令行：
    python publish_update.py --exe 路径 --version 1.2.0 --notes "更新说明" --token ghp_xxx

注意：本文件只是开发者发布工具，不会影响线上网站内容。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.request
import urllib.parse
from pathlib import Path

# ----------------------------------------------------------------------------
# 配置（只需改这里或首次在界面里填）
# ----------------------------------------------------------------------------
DEFAULT_OWNER = "yichenzi016-spec"
DEFAULT_REPO = "KuAi"
# 本工具所在目录的上级 = 官网仓库根（version.json 在这里）
WEBSITE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(__file__).resolve().parent / "publish_config.json"

REPO_API = "https://api.github.com/repos/{owner}/{repo}"
UPLOAD_API = "https://uploads.github.com/repos/{owner}/{repo}/releases/{rid}/assets"

# ★ 仓库外的安全 token 存储（绝不要放进仓库内，尤其官网是 Public 仓库）
EXTERNAL_TOKEN_PATH = Path.home() / ".workbuddy" / "publish_token"


def read_external_token() -> str:
    """从仓库外的安全位置读取 PAT（不进 git、不进公开仓库）。"""
    try:
        return EXTERNAL_TOKEN_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_external_token(token: str) -> None:
    """把 PAT 写到仓库外的安全位置。"""
    try:
        EXTERNAL_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        EXTERNAL_TOKEN_PATH.write_text(token.strip(), encoding="utf-8")
    except Exception as e:
        print(f"[警告] 无法保存外部 token: {e}")


# ----------------------------------------------------------------------------
# 配置读写（注意：token 绝不写进仓库内的 config）
# ----------------------------------------------------------------------------
def load_config() -> dict:
    cfg = {
        "token": "",
        "owner": DEFAULT_OWNER,
        "repo": DEFAULT_REPO,
        "website_dir": str(WEBSITE_DIR),
        "last_exe": "",
        "last_version": "",
    }
    if CONFIG_PATH.is_file():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


# ----------------------------------------------------------------------------
# GitHub API 封装
# ----------------------------------------------------------------------------
def _api_call(method: str, url: str, token: str,
              data: dict | None = None,
              raw_bytes: bytes | None = None,
              content_type: str = "application/json") -> tuple[int, object]:
    """返回 (status_code, parsed_json_or_text)。"""
    ctx = ssl.create_default_context()
    body = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "KuAi-Publisher",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if raw_bytes is not None:
        body = raw_bytes
        headers["Content-Type"] = content_type
    elif data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=600, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw
    except Exception as e:  # 网络层错误
        return -1, str(e)


def get_existing_release(token: str, owner: str, repo: str, tag: str) -> dict | None:
    """按 tag 查已存在的 release（用于幂等：已存在就复用）。"""
    status, data = _api_call(
        "GET", REPO_API.format(owner=owner, repo=repo) + f"/releases/tags/{tag}", token
    )
    if status == 200 and isinstance(data, dict):
        return data
    return None


def compute_sha256(file_path: Path) -> str:
    """计算安装包 SHA256（大写十六进制）。写入 version.json 供客户端下载后校验。"""
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def create_release(token: str, owner: str, repo: str, tag: str,
                  name: str, body: str) -> dict:
    """创建 release；若 tag 已存在则复用**并刷新说明**。返回 release 字典（含 id）。

    【2026-09-15 修 M1】重发同一版本号时（tag 已存在），旧代码直接复用、不更新 body，
    导致 Release 页面的更新说明永远停留在首次创建时的文案（Gitee/GitHub 均实测到：
    v1.0.1 的说明自 09-12 起我们重发两次都一个字没变）。现在对已存在的 Release 执行
    PATCH，保证页面说明与本次发布一致。
    """
    existing = get_existing_release(token, owner, repo, tag)
    if existing:
        rid = existing.get("id")
        if rid:
            st, patched = _api_call(
                "PATCH", REPO_API.format(owner=owner, repo=repo) + f"/releases/{rid}",
                token, data={"name": name, "body": body},
            )
            if st == 200 and isinstance(patched, dict):
                return patched
            raise RuntimeError(
                f"刷新 GitHub Release 说明失败 (HTTP {st}): {str(patched)[:200]}")
        return existing
    status, data = _api_call(
        "POST", REPO_API.format(owner=owner, repo=repo) + "/releases",
        token, data={
            "tag_name": tag,
            "name": name,
            "body": body,
            "draft": False,
            "prerelease": False,
        },
    )
    if status not in (200, 201) or not isinstance(data, dict):
        raise RuntimeError(f"创建 Release 失败 (HTTP {status}): {data}")
    return data


def upload_asset(token: str, owner: str, repo: str, release_id: int,
                file_path: Path, log) -> str:
    """上传安装包到 release；同名资产已存在则先删后传。返回浏览器下载地址。"""
    name = file_path.name
    # 删除已存在的同名资产（保证重发可覆盖）
    _, rel = _api_call(
        "GET", REPO_API.format(owner=owner, repo=repo) + f"/releases/{release_id}",
        token,
    )
    if isinstance(rel, dict):
        for asset in rel.get("assets", []):
            if asset.get("name") == name:
                # 【2026-09-15 修 H2】删除结果必须校验：旧代码丢弃返回值并无条件打印
                # "已删除旧资产"。GitHub 同名资产会以 "xxx-1.exe" 追加而非覆盖，删除
                # 静默失败会让 Release 里出现重复资产。失败即中止，不留下不确定状态。
                dst, ddata = _api_call("DELETE", asset["url"], token)
                if dst not in (200, 204):
                    raise RuntimeError(
                        f"删除 GitHub 旧资产失败 (HTTP {dst})：{name} — {str(ddata)[:200]}"
                    )
                log(f"  · 已删除旧资产 {name}")
                break
    size = file_path.stat().st_size
    log(f"  · 上传 {name} ({size/1024/1024:.1f} MB) …")
    with open(file_path, "rb") as fh:
        raw = fh.read()
    url = (UPLOAD_API.format(owner=owner, repo=repo, rid=release_id)
           + f"?name={urllib.parse.quote(name)}")
    status, data = _api_call(
        "POST", url, token, raw_bytes=raw,
        content_type="application/octet-stream",
    )
    if status not in (200, 201) or not isinstance(data, dict):
        raise RuntimeError(f"上传资产失败 (HTTP {status}): {data}")
    return data.get("browser_download_url", "")


# ----------------------------------------------------------------------------
# Gitee 国内镜像（免代理检查更新 + 下载的主用源）
# ----------------------------------------------------------------------------
# 账号安全等级达标并「公开」后，国内用户不开代理即可：
#   · 读取  https://gitee.com/kuai061102/kuai-release/raw/master/version.json
#   · 下载  https://gitee.com/kuai061102/kuai-release/releases/download/vX.Y.Z/xxx.exe
# 本段把「发布更新」自动同步到这个公开仓库，做到「每次都放在那」。
GITEE_OWNER = "kuai061102"
GITEE_REPO = "kuai-release"
GITEE_API = "https://gitee.com/api/v5"
GITEE_TOKEN_PATH = Path.home() / ".workbuddy" / "gitee_token"


class GiteePublishError(RuntimeError):
    """Gitee 主源发布失败。

    【2026-09-15 修 H1】Gitee 是国内用户的**主用下载源**（客户端 UPDATE_CHECK_URLS
    第一个就是它）。它失败时绝不能静默降级成 GitHub 地址后仍报「✅ 发布完成」——
    国内多数用户打不开 GitHub，那等于新版本事实上没有可用下载。因此有令牌但发布
    失败一律抛此异常，由 do_publish 显式中止并报失败。

    「未配置令牌」不算失败，那是明确的降级模式（只发 GitHub），由 do_publish 单独处理。
    """


def read_gitee_token() -> str:
    try:
        return GITEE_TOKEN_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


# 【2026-09-30 修】curl 可执行文件（Gitee API 必须走 curl，原因见 _gitee_req）。
_CURL = shutil.which("curl")


def _gitee_req_urllib(method: str, path: str, token: str,
                      data: dict | None = None,
                      raw_bytes: bytes | None = None,
                      content_type: str = "application/json",
                      timeout: int = 60):
    """旧实现（urllib），保留为「本机没有 curl」时的兜底。

    ⚠ 在装有 Gitee 前置 Baidu WAF 的网络里，urllib 的客户端指纹会被判为风险
    客户端，导致 `/api/v5/repos/**` 一律 HTML 403（`/api/v5/user` 是白名单，照
    样 200，极容易误判成「令牌失效」）。只有 curl 能稳定通过。详见 _gitee_req。
    """
    url = GITEE_API + path + (f"?access_token={token}" if "?" not in path else f"&access_token={token}")
    body = None
    headers = {"Accept": "application/json"}
    if raw_bytes is not None:
        body = raw_bytes
        headers["Content-Type"] = content_type
    elif data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except Exception as e:
        return -1, str(e)


def _gitee_req(method: str, path: str, token: str,
               data: dict | None = None,
               raw_bytes: bytes | None = None,
               content_type: str = "application/json",
               timeout: int = 60):
    """Gitee API 请求（**走 curl**）。

    【2026-09-30 修】改用 curl 发请求（原来用 urllib）。
    现象：本机 urllib 访问 `https://gitee.com/api/v5/repos/**` 一律收到
      HTTP 403 + 一张 Baidu WAF 拦截页（可见文案：「对不起，由于您的访问存在
      安全风险，已经被拦截，错误状态码：403」），而 `/api/v5/user` 却是 200，
      于是很容易被误判成「令牌失效 / 权限不足 / 仓库转私有」。
    取证（2026-09-30，同一台机器、同一个令牌、同一条网络）：
      · urllib：直连 / 经 127.0.0.1:2213 / 经 127.0.0.1:1080 —— 全部 403（WAF HTML）
      · curl  ：直连 / 经 127.0.0.1:2213 / 经 127.0.0.1:1080 —— 全部 200（正常 JSON）
      · 换成浏览器 UA、补全 sec-ch-ua/Sec-Fetch-* 等请求头、带 cookie —— 仍 403
      · 换一个完全无关的公开仓库（oschina/git-osc、mindspore/mindspore）—— 同样 403
      结论：不是令牌、不是代理、不是权限，而是 **TLS/客户端指纹**——WAF 认 curl、
      不认 urllib。故此处改用 curl（stdout 末尾用 `-w` 打状态码，body 与状态码
      用标记行分隔，保持与旧实现相同的 `(status, payload)` 返回契约）。
    没有 curl 时自动回退旧 urllib 实现（`_gitee_req_urllib`），保证工具不会因此报错。
    """
    if _CURL is None:
        return _gitee_req_urllib(method, path, token, data=data,
                                 raw_bytes=raw_bytes,
                                 content_type=content_type, timeout=timeout)
    url = GITEE_API + path + (f"?access_token={token}" if "?" not in path else f"&access_token={token}")
    marker = "\n__KUAI_HTTP__"
    cmd = [_CURL, "-sS", "-X", method,
           "--max-time", str(timeout),
           "-H", "Accept: application/json",
           "-H", "Expect:",  # 关掉 100-continue：大文件经代理上传时，代理返回 100 会被 curl 误读为最终状态码（HTTP 100）
           "-w", marker + "%{http_code}"]
    body: bytes | None = None
    if raw_bytes is not None:
        body = raw_bytes
        cmd += ["-H", f"Content-Type: {content_type}", "--data-binary", "@-"]
    elif data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        cmd += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, input=body, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout + 90)
    except Exception as e:
        return -1, str(e)
    out = proc.stdout.decode("utf-8", errors="replace")
    idx = out.rfind(marker)
    if idx < 0:
        err = proc.stderr.decode("utf-8", errors="replace")[:300]
        return -1, f"curl 未返回状态码：{err or out[:300]}"
    try:
        status = int(out[idx + len(marker):].strip())
    except Exception:
        status = -1
    payload = out[:idx]
    stripped = payload.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return status, json.loads(payload)
        except Exception:
            return status, payload
    return status, payload


def gitee_ensure_release(token: str, tag: str, name: str, body: str) -> dict:
    """按 tag 取已存在的 release；没有则建一个（target_commitish=master）。

    【2026-09-15 修 M1】tag 已存在时同步刷新 Release 页说明（PATCH），
    避免重发同版本号后页面说明陈旧。失败一律抛 GiteePublishError。
    """
    st, data = _gitee_req("GET",
        f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/tags/{tag}", token)
    if st == 200 and isinstance(data, dict):
        rid = data.get("id")
        if rid:
            # 【实测踩坑】Gitee 的 PATCH /releases/{id} 即便只改 name/body 也**强制要求
            # tag_name** —— 少了它直接 400 {"messages":["tag_name is missing"]}。
            # 旧实现没带 tag_name，PATCH 一直 400，而返回值又没检查，于是
            # 「说明已刷新」这件事从未真正发生过（09-12 至 09-15 重发多次都没更新）。
            stp, patched = _gitee_req("PATCH",
                f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{rid}", token,
                data={"tag_name": tag, "name": name, "body": body})
            if stp in (200, 201) and isinstance(patched, dict):
                return patched
            raise GiteePublishError(
                f"刷新 Release 说明失败 (HTTP {stp}): {str(patched)[:200]}")
        return data
    st2, data2 = _gitee_req("POST", f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases", token,
        data={"tag_name": tag, "target_commitish": "master", "name": name,
              "body": body, "draft": False, "prerelease": False})
    if st2 in (200, 201) and isinstance(data2, dict):
        return data2
    raise GiteePublishError(f"创建 Release 失败 (HTTP {st2}): {str(data2)[:200]}")


def gitee_upload_asset(token: str, release_id: int, file_path: Path, log) -> str:
    """上传安装包到 Gitee release（同名先删后传），返回浏览器下载地址。

    失败一律抛 GiteePublishError（含旧附件删除失败 / 上传失败），绝不静默返回空串。
    """
    name = file_path.name
    # Gitee 的 releases/{id} 返回的 assets 只有 name / browser_download_url，**不含 id**
    # （2026-09-12 实测），所以不能用它来精确定位/删除同名旧附件。
    # 正确做法：用 releases/{id}/attach_files 列表（这个端点**带 id**），
    # 删除所有同名旧附件后再上传，保证 release 里只有一份当前安装包。
    st, atts = _gitee_req("GET",
        f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{release_id}/attach_files", token)
    if not isinstance(atts, list):
        raise GiteePublishError(
            f"无法列出 Gitee 附件 (HTTP {st})：{str(atts)[:200]}"
            "（无法保证同名附件不重复，已中止）"
        )
    for att in atts:
        if isinstance(att, dict) and att.get("name") == name and att.get("id"):
            # 【2026-09-15 修 H2】旧代码丢弃 DELETE 返回值并无条件打印"已删除旧附件"。
            # Gitee 同名附件是**追加**（代码注释自己也写明），删除静默失败会造成
            # Release 里出现两个同名 exe，下载链接可能返回旧包。现在删除失败即中止。
            dst, dmsg = _gitee_req("DELETE",
                f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{release_id}/attach_files/{att['id']}",
                token)
            if dst not in (200, 204):
                raise GiteePublishError(
                    f"删除旧附件失败 (HTTP {dst})：{name} (id={att['id']}) — {str(dmsg)[:200]}"
                )
            log(f"  · [Gitee] 已删除旧附件 {name} (id={att['id']})")
    # 复核：删除后不得再存在同名附件（防止「删除静默无效」）
    st_v, atts_v = _gitee_req("GET",
        f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{release_id}/attach_files", token)
    if isinstance(atts_v, list) and any(
            isinstance(a, dict) and a.get("name") == name for a in atts_v):
        raise GiteePublishError(
            f"旧附件 {name} 删除后仍存在于 Gitee Release（删除未生效），已中止以避免重复附件"
        )
    raw = file_path.read_bytes()
    log(f"  · [Gitee] 上传 {name} ({len(raw)/1024/1024:.1f} MB) …")
    boundary = "----WebKitFormBoundaryKuAiGiteeUp"
    bnb = b"--" + boundary.encode() + b"\r\n"
    bnb += b'Content-Disposition: form-data; name="file"; filename="' + name.encode() + b'"\r\n'
    bnb += b"Content-Type: application/octet-stream\r\n\r\n"
    bnb += raw + b"\r\n"
    bnb += b"--" + boundary.encode() + b"--\r\n"
    st2, data2 = _gitee_req("POST",
        f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{release_id}/attach_files", token,
        raw_bytes=bnb, content_type=f"multipart/form-data; boundary={boundary}", timeout=560)
    if st2 in (200, 201) and isinstance(data2, dict):
        url = str(data2.get("browser_download_url", "")).strip()
        if url:
            return url
    raise GiteePublishError(f"上传安装包失败 (HTTP {st2}): {str(data2)[:200]}")


# ----------------------------------------------------------------------------
# Gitee 附件配额治理：只保留最新 N 个安装包
# ----------------------------------------------------------------------------
#: ★ Gitee Release 附件总量配额是**平台硬限 1 GB**，与仓库大小无关。
#: 一个安装包 ≈ 70～90 MB，所以大约 11 个包就顶到上限。
#: 【2026-12-08 事故】发布 2.4.6 时附件占用 971 MB / 1024 MB，上传被
#:   `HTTP 400 验证失败：文件大小已超出仓库附件配额 1 GB`
#: 拦下，整条发布链中止（version.json、官网页面、推送全都没执行）。
#: 因此发布流程内建「只留最新 N 个」的自动清理：**每新增一个就挤掉最老的一个**，
#: 稳态占用 ≈ N × 90 MB，不会再增长到撞墙。改这个数字前先想清楚：N 越大，
#: 越接近 1 GB 上限（N=11 就是满配额）。
GITEE_KEEP_INSTALLERS = 3


def _version_sort_key(tag: str):
    """把 tag 转成可比较的版本元组；无法解析时退化为 (0,)。

    不用字符串排序：`v2.4.10` 会排到 `v2.4.9` 前面，是错的。
    """
    nums = re.findall(r"\d+", str(tag or ""))
    return tuple(int(n) for n in nums) if nums else (0,)


def gitee_list_releases(token: str) -> list[dict]:
    """列出仓库全部 Release，按版本号升序（老 → 新）。

    ⚠ 这里**只用 releases 列表接口**（1 次请求）。它返回的 `assets` 数组
    **不含 size 字段**（2026-12-08 实测全是 None），据此统计体积会得出
    「占用 0 MB」的错误结论；真实体积只在 `releases/{id}/attach_files` 里。
    本模块的保留策略按「数量」而不是「体积」，正好绕开这个坑。
    """
    st, data = _gitee_req(
        "GET", f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases?per_page=100&page=1", token)
    if not isinstance(data, list):
        raise GiteePublishError(
            f"无法列出 Gitee Release (HTTP {st})：{str(data)[:200]}")
    # Gitee 按创建时间倒序返回，统一改成「版本号升序 = 从老到新」
    return sorted(data, key=lambda r: (_version_sort_key(r.get("tag_name")),
                                       r.get("id") or 0))


def gitee_prune_installers(token: str, keep: int = GITEE_KEEP_INSTALLERS,
                           log=print, protect_id: int | None = None) -> None:
    """只保留最新 `keep` 个安装包，删掉更老 Release 上的 exe 附件。

    【为什么内建】Gitee 附件配额硬限 1 GB（见 `GITEE_KEEP_INSTALLERS`）。
    规则：**每新增一个安装包，就删掉最老的一个**，稳态只留 keep 个。

    只删 `.exe` 附件 —— Release 自带的源码 zip / tar.gz 不占这个配额，也不该动。

    【失败策略】绝不抛异常。调用点通常在安装包**已上传成功之后**，清理失败
    不该让整条发布链报错（否则用户以为发布失败，可能重复发同一个版本号）。
    改为打印警告交人工兜底；下一轮发布还会再尝试一次。

    `protect_id` 指定的 Release（当前正在发布的那个）永不删除 —— 否则重发同一
    版本时可能把自己的包删掉。
    """
    if keep < 1:
        keep = 1
    try:
        rels = gitee_list_releases(token)
    except Exception as e:  # noqa: BLE001 —— 清理是增值动作，不能拖垮发布
        log(f"  · ⚠️ [Gitee] 跳过旧安装包清理（无法列出 Release）：{str(e)[:160]}")
        return

    # ★ 计数口径必须是「**确实带 exe 的 Release**」，不能按 Release 总数算：
    # 早期版本（v1.0.x / v1.1.x / v2.0.x）只传过源码，从来没传过安装包。
    # 按总数算会把它们全当成「待清理」，白跑几十次请求，还会打出
    # 「有 N 个旧 Release 待清理但一个都没删掉」这种误导性警告。
    protected, victims = 0, []
    for rel in reversed(rels):          # 新 → 老
        rid, tag = rel.get("id"), rel.get("tag_name")
        if not rid:
            continue
        if protect_id and rid == protect_id:
            protected += 1              # 当前正在发布的 Release 占一个保护位
            continue
        st, atts = _gitee_req(
            "GET", f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{rid}/attach_files", token)
        if not isinstance(atts, list):
            log(f"  · ⚠️ [Gitee] 读取 {tag} 附件失败 (HTTP {st})，跳过")
            continue
        exes = [a for a in atts
                if isinstance(a, dict) and a.get("id")
                and str(a.get("name") or "").lower().endswith(".exe")]
        if not exes:
            continue                    # 该版本没有安装包，不占配额，不用管
        if protected < keep:
            protected += 1
            continue
        victims.append((rel, exes))

    if not victims:
        log(f"  · [Gitee] 安装包未超过 {keep} 个，无需清理")
        return

    removed, freed = 0, 0
    for rel, exes in victims:
        rid, tag = rel.get("id"), rel.get("tag_name")
        if not rid:
            continue
        for att in exes:
            nm = str(att.get("name") or "")
            size = int(att.get("size") or 0)
            dst, dmsg = _gitee_req(
                "DELETE",
                f"/repos/{GITEE_OWNER}/{GITEE_REPO}/releases/{rid}/attach_files/{att['id']}",
                token)
            if dst in (200, 204):
                removed += 1
                freed += size
                log(f"  · [Gitee] 清理旧安装包 {nm}（{size / 1048576:.1f} MB）")
            else:
                log(f"  · ⚠️ [Gitee] 删除 {nm} 失败 (HTTP {dst})：{str(dmsg)[:120]}")

    if removed:
        log(f"  · [Gitee] 已保留最新 {keep} 个安装包，清理 {removed} 个，"
            f"释放 {freed / 1048576:.1f} MB")
    else:
        log(f"  · ⚠️ [Gitee] 有 {len(victims)} 个旧 Release 待清理，但一个附件都没删掉"
            f"（下轮发布仍可能撞配额，请手动检查）")


def gitee_push_version_json(token: str, payload: dict, log) -> None:
    """把 version.json 推到 kuai-release 的 master 分支（不存在则建，存在则更新）。

    2026-09-12 修：原先只在 HTTP 422 且 message 以 "already" 开头时才走 sha 更新分支，
    但 Gitee 实际返回的是 **400 + {"message":"文件名已存在"}**，导致重发时 version.json
    永远更新不了。改为「先 GET 取 sha，有 sha 就 PUT，无 sha 才 POST」，不再依赖状态码。

    2026-09-15 修 M2：payload 由调用方一次性构造（与本地 version.json 完全同一份 dict），
    序列化与本地走同一个 `_serialize_version_json`，从根本上杜绝「双端字段不一致」
    （旧代码本地保留旧 min_supported、Gitee 硬写新版本号，只是恰好相等才没暴露）。
    失败不再仅打日志：抛 GiteePublishError，避免「国内主源的公告牌没更新」却报成功。
    """
    import base64
    b64 = base64.b64encode(_serialize_version_json(payload).encode("utf-8")).decode()
    msg = f"发布 v{payload.get('version','')}：更新 version.json"
    sha = None
    stg, gd = _gitee_req("GET",
        f"/repos/{GITEE_OWNER}/{GITEE_REPO}/contents/version.json?ref=master", token)
    if stg == 200 and isinstance(gd, dict):
        sha = gd.get("sha")
    if sha:
        st, data = _gitee_req("PUT",
            f"/repos/{GITEE_OWNER}/{GITEE_REPO}/contents/version.json", token,
            data={"content": b64, "message": msg, "branch": "master", "sha": sha})
    else:
        st, data = _gitee_req("POST",
            f"/repos/{GITEE_OWNER}/{GITEE_REPO}/contents/version.json", token,
            data={"content": b64, "message": msg, "branch": "master"})
    if st in (200, 201):
        log("  · [Gitee] version.json 已更新")
    else:
        raise GiteePublishError(
            f"version.json 推送失败 (HTTP {st}): {str(data)[:200]}"
            "（国内用户的更新公告牌未更新，已中止）"
        )


def gitee_publish(token: str, exe_path: Path, tag: str, version: str,
                  notes: str, log) -> str:
    """确保 Gitee 公开仓库有对应 release 并上传安装包，返回下载地址。

    返回空串 = 「未启用」：没有配置 Gitee 令牌，降级为只发 GitHub。
    失败（有令牌但建 Release / 删附件 / 上传 / 推 version.json 出问题）
    一律抛 GiteePublishError，由 do_publish 显式中止。
    """
    if not token:
        log("  · ⚠️ [Gitee] 缺少 Gitee 令牌，跳过国内镜像（仓库外 ~/.workbuddy/gitee_token）")
        return ""
    rel = gitee_ensure_release(token, tag, f"KuAi视频助手 v{version}", notes)
    if not rel or not rel.get("id"):
        raise GiteePublishError("无法创建/获取 Release（仓库是否已设为「公开」？）")
    rid = rel["id"]

    # 【2026-12-08 新增】附件配额是 1 GB 硬限，满了就 HTTP 400 整条发布中止。
    # 撞配额时先按「保留 keep-1 个」腾空间，再重试一次上传；非配额错误直接抛出。
    try:
        url = gitee_upload_asset(token, rid, exe_path, log)
    except GiteePublishError as up_err:
        if "配额" not in str(up_err):
            raise
        log("  · ⚠️ [Gitee] 附件配额已满，先腾出空间再重试一次 …")
        gitee_prune_installers(token, max(1, GITEE_KEEP_INSTALLERS - 1),
                               log, protect_id=rid)
        url = gitee_upload_asset(token, rid, exe_path, log)

    # 上传成功后再收敛一次：此时新包已在列表里，正好挤掉最老的一个。
    # 这就是「每新增一个安装包，就删掉一个老包」的落地位置。
    gitee_prune_installers(token, GITEE_KEEP_INSTALLERS, log, protect_id=rid)
    return url


# ----------------------------------------------------------------------------
# version.json + git
# ----------------------------------------------------------------------------
# 由本工具统一管理的字段；其余字段（用户/历史遗留的扩展键）原样保留。
_MANAGED_VERSION_KEYS = ("version", "url", "url_mirror", "notes", "mandatory",
                         "sha256", "size", "min_supported")


def _serialize_version_json(payload: dict) -> str:
    """version.json 的唯一序列化入口（本地写盘与 Gitee 推送共用，保证双端逐字节一致）。"""
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写文本：先写同目录临时文件，再 os.replace 覆盖目标。

    【2026-09-29 修】本机实测 version.json 被某个后台进程以
    「FILE_SHARE_READ|FILE_SHARE_DELETE 但不含 FILE_SHARE_WRITE」打开（微软 Defender /
    索引器 / 编辑器预览等常见），此时直接 `path.write_text()` 会抛
    `PermissionError [Errno 13]`（读得到、删得掉、就是写不进去），发布流程会在第 4 步中止。
    改为「临时文件 + os.replace」后，因为目标文件的**删除/替换**权限仍在，可稳定绕过该锁，
    同时顺带获得「写一半崩了不会留半个 JSON」的原子性。
    """
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def update_version_json(website_dir: Path, version: str, url: str,
                        notes: str, mandatory: bool, url_mirror: str = "",
                        sha256: str = "", min_supported: str = "",
                        size: int = 0) -> dict:
    """重写本地 version.json 并**返回**实际写入的 payload（供 Gitee 侧复用同一份）。

    注意：保留原有文件里本工具不负责的额外字段，否则每次发布都会把它们静默删掉
    （2026-09-10 修）。url_mirror 是海外/代理兜底下载地址（GitHub Releases）。
    sha256：安装包摘要，客户端下载后可校验完整性（2026-09-15 新增 M5）。
    min_supported：未显式传入时沿用原文件里的值（不擅自改成"新版本号"）。

    【2026-09-15 修 M2】返回值为「本次实际写入的完整 payload」。调用方把它原样交给
    Gitee 写入端，双端就是同一份 dict 的同一份序列化结果，结构上不可能再分叉
    （旧代码 Gitee 侧硬写 min_supported=新版本号、本地侧保留旧值）。
    """
    path = website_dir / "version.json"
    old: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                old = loaded
        except Exception:
            old = {}
    extra = {k: v for k, v in old.items() if k not in _MANAGED_VERSION_KEYS}
    payload = {
        "version": version,
        "url": url,
        "url_mirror": url_mirror,
        "notes": notes,
        "mandatory": bool(mandatory),
    }
    if sha256:
        payload["sha256"] = sha256
    if size:
        payload["size"] = int(size)
    if not min_supported:
        # 沿用原文件的 min_supported（若有）——它是「最低可支持版本」的地板，
        # 不应随每次发版被抬到当前版本（否则一旦客户端实现该字段就会强制升级）。
        min_supported = str(old.get("min_supported", "") or "").strip()
    if min_supported:
        payload["min_supported"] = min_supported
    payload.update(extra)
    _atomic_write_text(path, _serialize_version_json(payload))
    return payload


# ----------------------------------------------------------------------------
# 官网页面的版本号同步（2026-09-15 新增，修 H4）
# ----------------------------------------------------------------------------
# 背景：官网 index/guide/features 共 5 处下载按钮写死 `.../download/v1.0.1/...Setup-1.0.1.exe`
# ，而本工具原先只更新 version.json、**完全不碰 HTML**。结果是每发一版都要人工改 5 处，
# 一旦漏改，官网就挂着一个不存在的旧包地址（用户点下载直接 404）。
#
# 现在：assets/script.js 在前端按 [data-download] / [data-version] 动态改写（首选读
# Gitee raw 的 version.json，页面内容滞后也不影响）；本函数则在**发布时**把这些静态
# 兜底值也一并改成新版本 —— 前端脚本被拦或执行失败时，页面仍然是正确的。
#
# 只改写「明确标记」的位置，绝不全局替换版本号：
#   · 下载 URL 里的 vX.Y.Z 与 Setup-X.Y.Z.exe（无歧义）
#   · <a data-download ...> 标签内的 VX.Y.Z
#   · 带 data-version 标记的元素内的 VX.Y.Z
#   · <title> 内的 VX.Y.Z
# 版本历史（如 <div class="log-item"> 里「2026-09 · V1.0.1 首个正式版」）**不动**。
_DL_URL_RE = re.compile(
    r"(releases/download/)v\d+\.\d+\.\d+(/VideoPromptAssistant-Setup-)\d+\.\d+\.\d+(\.exe)")
_ANCHOR_RE = re.compile(r"<a\b[^>]*\bdata-download\b[^>]*>.*?</a>", re.S | re.I)
_DV_TAG_RE = re.compile(
    r"(<[a-zA-Z][^>]*\bdata-version\b[^>]*>)(.*?)(</[a-zA-Z]+>)", re.S)
_TITLE_RE = re.compile(r"(<title>)(.*?)(</title>)", re.S | re.I)
_VER_IN_TEXT_RE = re.compile(r"V\d+\.\d+\.\d+")


def sync_page_download_links(website_dir: Path, version: str, log) -> int:
    """把官网页面里写死的下载地址/版本号同步到 version。返回被修改的文件数。"""
    changed = 0
    for name in ("index.html", "guide.html", "features.html"):
        page = website_dir / name
        if not page.is_file():
            continue
        try:
            html = page.read_text(encoding="utf-8")
        except OSError:
            continue
        new = _DL_URL_RE.sub(
            lambda m: f"{m.group(1)}v{version}{m.group(2)}{version}{m.group(3)}", html)
        new = _ANCHOR_RE.sub(
            lambda m: _VER_IN_TEXT_RE.sub(f"V{version}", m.group(0)), new)
        new = _DV_TAG_RE.sub(
            lambda m: m.group(1) + _VER_IN_TEXT_RE.sub(f"V{version}", m.group(2)) + m.group(3),
            new)
        new = _TITLE_RE.sub(
            lambda m: m.group(1) + _VER_IN_TEXT_RE.sub(f"V{version}", m.group(2)) + m.group(3),
            new)
        if new != html:
            _atomic_write_text(page, new)
            changed += 1
            log(f"  · {name} 下载地址/版本号已同步为 V{version}")
    return changed


# 本机 git 的 credential.helper=manager 会让 pull/push **静默失败**
# ——退出码 128、stdout/stderr **全空**，日志里只留下一句空洞的「push 失败：」。
# 2026-09-13 实测踩过：以为发布成功，实则远端一个字节没动。清空 helper + askpass 即恢复。
#
# 【2026-12-09 补】`-c http.proxy=` / `-c https.proxy=` 两次清空代理配置。
# 本机全局 `http.proxy` 长期指向 127.0.0.1:1080（早已失效的本地代理），
# git 于是报 "Failed to connect to gitee.com:443 over proxy"，2026-12-09 发 2.4.7
# 时官网推送就是这么被拦下的，只能退回 API 通道。官方仓库 GitHub/Gitee 国内可直连，
# 显式清空代理比依赖用户机器配置可靠。
_GIT_SAFE = [
    "-c", "credential.helper=",
    "-c", "core.askpass=",
    "-c", "http.proxy=",
    "-c", "https.proxy=",
]


def _git(website_dir: Path, args, timeout: int = 300, env: dict | None = None):
    """跑 git 命令，返回 (rc, 合并输出)。按 UTF-8 解码字节，避免 GBK 控制台乱码。"""
    try:
        p = subprocess.run(["git"] + args, cwd=str(website_dir),
                           capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return -1, f"TIMEOUT >{timeout}s"
    out = (p.stdout or b"").decode("utf-8", "replace")
    err = (p.stderr or b"").decode("utf-8", "replace")
    return p.returncode, (out + err).strip()


def _git_config_env(token: str) -> dict:
    """把 GitHub PAT / 代理通过 **环境变量** 注入 git 配置，避免出现在命令行。

    【2026-09-15 修 L7】旧做法用
        -c url."https://<token>@github.com/".insteadOf="https://github.com/"
    把令牌拼进 argv —— Windows 上任何同用户进程都能通过命令行读取到该令牌。
    改用 Git 官方支持的 GIT_CONFIG_COUNT / GIT_CONFIG_KEY_n / GIT_CONFIG_VALUE_n
    环境变量形式传同样的配置（Git ≥ 2.31；本机实测 2.52），令牌不再出现在命令行。

    为什么仍需 insteadOf：2026-09-13 实测 `credential.helper=` 会禁用凭据导致 push
    静默失败（exit 128、输出全空）。把 PAT 嵌进 URL 才能绕开凭据管理器。
    代理同样注入，避免读到仓库 .git/config 里陈旧的 localhost:1080。
    """
    env = dict(os.environ)
    entries: list[tuple[str, str]] = []
    if token:
        entries.append((f"url.https://{token}@github.com/.insteadOf",
                        "https://github.com/"))
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    if proxy:
        entries.append(("http.proxy", proxy))
        entries.append(("https.proxy", proxy))
    # 叠加到调用方可能已有的 GIT_CONFIG_* 之上（避免覆盖丢失）
    base = 0
    try:
        base = int(os.environ.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        base = 0
    for i, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{base + i}"] = key
        env[f"GIT_CONFIG_VALUE_{base + i}"] = value
    env["GIT_CONFIG_COUNT"] = str(base + len(entries))
    return env


def git_commit_push(website_dir: Path, version: str, log,
                    token: str = "") -> bool:
    """提交并推送官网仓库。返回是否**完整成功**（add/commit/pull/push 全部 OK）。

    令牌与代理通过环境变量注入（见 _git_config_env），不出现在命令行。
    """
    log("  · git add / commit / pull --rebase / push …")
    env = _git_config_env(token)

    # 1) 先提交本地改动，再 rebase 远端。
    #    顺序不能反：若先 pull 后 commit，此刻 version.json 已是刚被重写过的**脏文件**，
    #    `pull --rebase` 会因「cannot pull with rebase: You have unstaged changes」直接拒绝。
    #
    #    【2026-09-15 修】原实现只 `add version.json`，于是任何**其它**网站改动
    #    （如 index/guide/features.html 的下载按钮、assets/script.js）会一直处于
    #    「已修改未暂存」状态 —— 既不会被提交，又会让 `pull --rebase` 直接失败
    #    （实测报 "cannot pull with rebase: You have unstaged changes"），
    #    整个官网推送静默卡死。官网是专用仓库，改为 `add -A` 把全部改动一起提交。
    rc, out = _git(website_dir, ["add", "-A"], env=env)
    if rc != 0:
        log(f"  · ⚠️ git add 失败：{out[-300:]}" if out
            else f"  · ⚠️ git add 失败（退出码 {rc}，无任何输出）")
        return False

    rc, out = _git(website_dir, ["commit", "-m", f"发布 v{version}：更新 version.json"],
                   env=env)
    if rc != 0 and "nothing to commit" not in out:
        log(f"  · ⚠️ git commit 失败：{out[-300:]}" if out
            else f"  · ⚠️ git commit 失败（退出码 {rc}，无任何输出）")
        return False

    # 2) 与远端对齐。GitHub Action 机器人会并发提交 "chore: sync download count"，
    #    不拉取会因 "fetch first" 被拒（2026-09-12 真实发生）。
    #    加 --autostash 兜底：万一步骤 1 之后仍有未暂存改动，也不会让拉取中止。
    #
    #    【2026-12-09 改】`--rebase` → `--no-rebase`。
    #    本地分支历史里已经存在合并提交（本地提交 + 直推 github.com 失败后经 API
    #    通道产生的「同内容异哈希」提交合并过），此时 rebase 会走 fork-point 语义，
    #    把**早已合入上游的旧提交**重新往上游重放 —— 2.4.8 发布时实测报
    #    "Could not apply 608726d... 发布 v2.4.6：更新 version.json" 并中止。
    #    远端对我们而言只有机器人写的 downloads.json，用 merge 对齐语义等价、
    #    且不会重写历史，不会再撞这种冲突。
    rc, out = _git(website_dir, _GIT_SAFE + ["pull", "--no-rebase", "--autostash", "--no-edit"],
                   env=env)
    if rc != 0:
        log(f"  · ⚠️ git pull 失败：{out[-300:]}" if out
            else f"  · ⚠️ git pull 失败（退出码 {rc}，无任何输出）")
        # 拉取半途失败同样可能留下中间状态，显式复位，否则仓库脏住后续全报错。
        _git(website_dir, ["merge", "--abort"], env=env)
        _git(website_dir, ["rebase", "--abort"], env=env)

    # 3) 推送
    rc, out = _git(website_dir, _GIT_SAFE + ["push", "origin", "main"], env=env)
    if rc != 0:
        if not out:
            log(f"  · ⚠️ push 失败（退出码 {rc}，且**无任何输出**）。"
                "该特征通常是 credential.helper 拦截或网络/代理问题；"
                "请在官网目录手动执行  git push origin main  查看真实原因。")
        else:
            log(f"  · ⚠️ push 失败：{out[-300:]}")
        return False
    log("  · push 成功")
    return True


# ----------------------------------------------------------------------------
# 官网推送兜底通道：GitHub REST API（2026-09-16 新增，修 H6）
# ----------------------------------------------------------------------------
# 背景（用户真实反馈）：安装包已经发了 1.0.2，官网页面却一直显示 1.0.1。
# 根因是**网络策略只放行 api.github.com，拦截 github.com / codeload**
# （git push 实测 502 Bad Gateway / Connection was reset）。而 github.com 是
# GitHub Pages 的推送入口，于是「官网页面更新」这一步在受限网络下永远失败，
# 线上页面就永远停在旧版本 —— 客户端能检测到更新，用户点官网下载却是旧包。
#
# 本函数用 GitHub **Git Data API**（blob → tree → commit → 更新 ref）完成同一次提交，
# 全程只走 api.github.com（实测可达），作为 git push 失败后的兜底通道。
#
# 幂等且安全：
#   · 先比对「本地文件 blob 摘要」与「远端树摘要」，只上传真正变化的文件；
#   · tree 以远端当前树为 base_tree，因此**不会回退**机器人提交的 downloads.json；
#   · 可安全重跑，第二次运行会直接判定「远端已是最新」。
def _git_blob_sha(website_dir: Path, rel: str) -> str:
    """本地文件的 git blob 摘要（与远端树里的 sha 同一算法，可直接比对）。"""
    rc, out = _git(website_dir, ["hash-object", "--", rel])
    return out.strip() if rc == 0 else ""


def gh_api_push_website(website_dir: Path, token: str, owner: str, repo: str,
                        version: str, log, allow_delete: bool = False) -> bool:
    """走 api.github.com 把官网工作区内容提交到 main。返回是否成功。

    allow_delete：是否允许删除「远端有、本地无」的文件。默认 False —— 本流程从不
    主动下线站点文件，而一旦本地清单读不全（编码 / 忽略规则），误判成「待删」的代价
    是不可逆的线上资源丢失（发布前实测：非 ASCII 路径会被误判，见下方 quotepath 修复）。
    """
    if not token:
        log("  · ⚠️ [API] 无 GitHub 令牌，无法走 API 兜底推送")
        return False
    api = REPO_API.format(owner=owner, repo=repo)

    # 1) 取远端 main 的当前提交与树（作为 base_tree）
    st, ref = _api_call("GET", f"{api}/git/ref/heads/main", token)
    if st != 200 or not isinstance(ref, dict):
        log(f"  · ⚠️ [API] 读取远端 main 失败 (HTTP {st})：{str(ref)[:200]}")
        return False
    head_sha = str((ref.get("object") or {}).get("sha", "")).strip()
    if not head_sha:
        log("  · ⚠️ [API] 远端 main 缺少 sha")
        return False
    st, commit = _api_call("GET", f"{api}/git/commits/{head_sha}", token)
    if st != 200 or not isinstance(commit, dict):
        log(f"  · ⚠️ [API] 读取远端提交失败 (HTTP {st})")
        return False
    base_tree = str((commit.get("tree") or {}).get("sha", "")).strip()
    remote: dict[str, str] = {}
    st, tree = _api_call("GET", f"{api}/git/trees/{base_tree}?recursive=1", token)
    if st == 200 and isinstance(tree, dict):
        for e in tree.get("tree", []):
            if isinstance(e, dict) and e.get("type") == "blob":
                remote[str(e.get("path", ""))] = str(e.get("sha", ""))
    else:
        log(f"  · ⚠️ [API] 读取远端树失败 (HTTP {st})：{str(tree)[:150]}")

    # 2) 本地文件清单（受 .gitignore 约束，避免把 __pycache__ 之类推上去）
    # 【2026-09-16 修】必须关掉 core.quotepath：git 默认把非 ASCII 路径转义成八进制
    # （assets/二维码.png → "assets/\347\242\274\347\240\201.png"），与远端树里的真实
    # UTF-8 路径对不上 —— 既会把正常资源误判成「远端独有」而删除，也会把本地改动的
    # 中文名文件以转义名推上去。发布前实测：不关会误删线上 assets/二维码.png。
    rc, out = _git(website_dir, ["-c", "core.quotepath=false",
                                 "ls-files", "--cached", "--others",
                                 "--exclude-standard"])
    if rc != 0:
        log(f"  · ⚠️ [API] 枚举本地文件失败：{out[-200:]}")
        return False
    local_files = [ln.strip().replace("\\", "/")
                   for ln in out.splitlines() if ln.strip()]
    local_set = set(local_files)

    to_upload: list[tuple[str, Path]] = []
    for rel in local_files:
        p = website_dir / rel
        if not p.is_file():
            continue
        if _git_blob_sha(website_dir, rel) != remote.get(rel, ""):
            to_upload.append((rel, p))
    only_remote = sorted(r for r in remote if r not in local_set)
    if only_remote and not allow_delete:
        log(f"  · ⚠️ [API] 远端有本地不存在的文件 {len(only_remote)} 个，默认不删除"
            f"（如需删除请显式开启 allow_delete）：{', '.join(only_remote[:5])}")
    to_delete = only_remote if allow_delete else []

    if not to_upload and not to_delete:
        log("  · [API] 远端内容已是最新，无需推送")
        return True
    log(f"  · [API] 待推送 {len(to_upload)} 个文件"
        + (f"，删除 {len(to_delete)} 个" if to_delete else "") + " …")

    # 3) 逐文件建 blob
    import base64
    tree_entries: list[dict] = []
    for rel, p in to_upload:
        try:
            content = base64.b64encode(p.read_bytes()).decode("ascii")
        except OSError as e:
            log(f"  · ⚠️ [API] 读取 {rel} 失败：{e}")
            return False
        st, blob = _api_call("POST", f"{api}/git/blobs", token,
                             data={"content": content, "encoding": "base64"})
        if st not in (200, 201) or not isinstance(blob, dict) or not blob.get("sha"):
            log(f"  · ⚠️ [API] 创建 blob 失败 {rel} (HTTP {st})：{str(blob)[:200]}")
            return False
        tree_entries.append({"path": rel, "mode": "100644",
                             "type": "blob", "sha": blob["sha"]})
    for rel in to_delete:
        # sha=None 表示删除该路径（远端有、本地已无）
        tree_entries.append({"path": rel, "mode": "100644",
                             "type": "blob", "sha": None})

    # 4) 建 tree（以远端树为基，只覆盖变化项 —— 不回退机器人提交）
    st, ntree = _api_call("POST", f"{api}/git/trees", token,
                          data={"base_tree": base_tree, "tree": tree_entries})
    if st not in (200, 201) or not isinstance(ntree, dict) or not ntree.get("sha"):
        log(f"  · ⚠️ [API] 创建 tree 失败 (HTTP {st})：{str(ntree)[:200]}")
        return False

    # 5) 建提交（父提交 = 刚读到的远端 head，保证是快进）
    st, ncommit = _api_call("POST", f"{api}/git/commits", token,
                            data={"message": f"发布 v{version}：更新官网页面与 version.json",
                                  "tree": ntree["sha"], "parents": [head_sha]})
    if st not in (200, 201) or not isinstance(ncommit, dict) or not ncommit.get("sha"):
        log(f"  · ⚠️ [API] 创建提交失败 (HTTP {st})：{str(ncommit)[:200]}")
        return False

    # 6) 更新 ref（force=False：非快进会失败，绝不强推覆盖）
    st, upd = _api_call("PATCH", f"{api}/git/refs/heads/main", token,
                        data={"sha": ncommit["sha"], "force": False})
    if st not in (200, 201) or not isinstance(upd, dict):
        log(f"  · ⚠️ [API] 更新 main 失败 (HTTP {st})：{str(upd)[:200]}")
        return False
    log(f"  · ✅ [API] 官网已推送（远端 commit {ncommit['sha'][:8]}）")
    return True


# ----------------------------------------------------------------------------
# 主发布流程
# ----------------------------------------------------------------------------
def do_publish(token: str, owner: str, repo: str, website_dir: Path,
               exe_path: Path, version: str, notes: str, mandatory: bool,
               log) -> bool:
    try:
        if not token:
            raise ValueError("缺少 GitHub 令牌(PAT)，请在界面里粘贴一次。")
        if not exe_path.is_file():
            raise FileNotFoundError(f"找不到安装包：{exe_path}")
        if not _valid_version(version):
            raise ValueError("版本号格式应为 X.Y.Z，例如 1.2.0")
        tag = f"v{version}"

        # 安装包摘要：写入 version.json，客户端下载后可校验完整性（修 M5）。
        sha256 = compute_sha256(exe_path)
        exe_size = exe_path.stat().st_size
        log(f"  · 安装包 {exe_path.name}：{exe_size} 字节，SHA256={sha256}")

        log(f"[1/5] GitHub 创建 Release {tag} …")
        rel = create_release(token, owner, repo, tag,
                             f"KuAi视频助手 v{version}", notes)
        release_id = rel.get("id")
        if not release_id:
            raise RuntimeError("Release 缺少 id")
        log(f"[2/5] GitHub 上传安装包 …")
        # 【2026-09-16 修 H5】GitHub 资产上传失败必须**降级为警告**，不能中止整个发布。
        # 实测本机网络策略只放行 api.github.com，**拦截 uploads.github.com**（HTTP 502）。
        # 旧代码让 upload_asset 的 RuntimeError 直接冒泡到 do_publish 的兜底 except，
        # 于是发布在「第 2 步」就 return False —— 连国内主源 Gitee 都不会执行，
        # 国内用户（打不开 GitHub）等于拿不到新版本。GitHub 只是海外兜底镜像，
        # 真正决定发布是否成立的是 Gitee 主源，因此这里改为可降级。
        gh_uploaded = False
        gh_url = ""
        try:
            gh_url = upload_asset(token, owner, repo, release_id, exe_path, log)
            gh_uploaded = bool(gh_url)
        except Exception as up_err:  # noqa: BLE001 —— 网络受限常见，非发布致命错
            log(f"  · ⚠️ GitHub 上传失败（降级为非致命，主源 Gitee 不受影响）："
                f"{str(up_err)[:200]}")
        if not gh_url:
            # 兜底：用约定 URL（GitHub Releases 下载地址规律）
            gh_url = (f"https://github.com/{owner}/{repo}/releases/"
                      f"download/{tag}/{urllib.parse.quote(exe_path.name)}")
            log("  · ⚠️ GitHub 兜底地址按约定 URL 生成（资产未上传，海外用户可走主源）")

        log(f"[3/5] Gitee 国内镜像：建 Release + 上传安装包 …")
        gitee_token = read_gitee_token()
        gitee_degraded = not bool(gitee_token)   # 未配置令牌 = 明确的降级模式
        if gitee_degraded:
            log("  · ⚠️ [Gitee] 未配置令牌 → 降级为「仅 GitHub」发布；"
                "国内未开代理的用户可能无法下载。")
            gitee_url = ""
        else:
            # 【2026-09-15 修 H1】有令牌却失败 = 国内主源不可用，必须显式中止，
            # 绝不能退回 GitHub 地址后仍报「发布完成」（国内用户打不开 GitHub）。
            gitee_url = gitee_publish(gitee_token, exe_path, tag, version, notes, log)

        # version.json 主用地址 = Gitee（国内免代理）；兜底 = GitHub（海外/代理）
        primary_url = gitee_url or gh_url
        log(f"[4/5] 更新 version.json → {version}（url=Gitee, url_mirror=GitHub）")
        # 【2026-09-15 修 M2】本地写盘与 Gitee 推送使用同一份 payload（update_version_json
        # 的返回值），双端字段不可能再分叉（旧代码 Gitee 侧硬写 min_supported=新版本号）。
        payload = update_version_json(website_dir, version, primary_url, notes,
                                      mandatory, gh_url, sha256=sha256,
                                      size=exe_size)
        if gitee_url:
            gitee_push_version_json(gitee_token, payload, log)
        # 【2026-09-15 修 H4】把官网页面里写死的下载地址/版本号同步到新版本。
        # 旧流程只更新 version.json、不碰 HTML，每发一版都得人工改 5 处按钮，
        # 漏改就会在官网挂出 404 的旧包地址。
        log("[4.5/5] 同步官网页面下载地址与版本号 …")
        sync_page_download_links(website_dir, version, log)
        log("[5/5] 推送官网仓库 …")
        website_pushed = git_commit_push(website_dir, version, log, token=token)
        if not website_pushed:
            # 【2026-09-16 修 H6】本机网络常拦截 github.com（git 通道 502/连接重置），
            # 但 api.github.com 可达。git push 失败后自动改走 GitHub Git Data API，
            # 否则官网页面会永远停在旧版本（用户真实反馈过这个现象）。
            log("  · git 通道不可用（本机网络常拦截 github.com），改走 GitHub API 兜底推送 …")
            website_pushed = gh_api_push_website(
                website_dir, token, owner, repo, version, log)

        # 【2026-09-16 修 H5】发布是否成立，取决于「国内主源 Gitee 可用」+「官网已同步」。
        # GitHub 是海外兜底镜像，其上传受本机网络策略影响（uploads.github.com 常被拦），
        # 不应作为否定整个发布的条件；但仍如实打印，绝不掩盖。
        all_ok = bool(gitee_url) and website_pushed
        if all_ok:
            log("✅ 发布完成！软件内「检查更新」稍后即可检测到 v" + version)
        else:
            log("⚠️ 发布流程已执行，但**并非全部成功**，请逐项确认：")
            if not gitee_url:
                log("   · Gitee 国内主源未上传（降级为仅 GitHub）")
            if not website_pushed:
                log("   · 官网仓库未推送（GitHub Pages 上的 version.json 可能陈旧；"
                    "客户端主读 Gitee，通常不影响更新检测）")
        if not gh_uploaded:
            log("   ⚠️ GitHub 兜底源未上传安装包（本机到 uploads.github.com 的通道受限）；"
                "国内主源 Gitee 不受影响，海外用户可另外获取。")
        log("   国内下载（主用）：" + primary_url)
        log("   海外下载（兜底）：" + gh_url)
        log(f"   安装包 SHA256：{sha256}")
        return all_ok
    except GiteePublishError as ge:
        log(f"❌ 发布失败（国内主源 Gitee）：{ge}")
        log("   已中止：Gitee 是国内用户的默认下载源。跳过它会把 GitHub 地址当作主源，")
        log("   国内多数用户打不开 GitHub → 等于新版本没有可用下载。")
        return False
    except Exception as e:
        log(f"❌ 发布失败：{e}")
        return False


def _valid_version(v: str) -> bool:
    parts = v.strip().lstrip("vV").split(".")
    if len(parts) != 3:
        return False
    return all(p.isdigit() for p in parts)


# ----------------------------------------------------------------------------
# GUI（有桌面就显示，否则回退命令行）
# ----------------------------------------------------------------------------
def run_gui(cfg: dict) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext

    root = tk.Tk()
    root.title("KuAi 一键发布更新")
    root.geometry("620x560")

    def browse_exe():
        p = filedialog.askopenfilename(
            title="选择安装包",
            initialdir=os.path.dirname(cfg.get("last_exe") or ""),
            filetypes=[("安装包", "*.exe"), ("所有文件", "*.*")])
        if p:
            exe_var.set(p)
            cfg["last_exe"] = p

    def browse_dir():
        d = filedialog.askdirectory(title="选择官网仓库目录",
                                    initialdir=cfg.get("website_dir"))
        if d:
            dir_var.set(d)
            cfg["website_dir"] = d

    frm = tk.Frame(root, padx=14, pady=12)
    frm.pack(fill="both", expand=True)

    tk.Label(frm, text="GitHub 令牌(PAT)：", anchor="w").pack(fill="x")
    token_var = tk.StringVar(value=read_external_token() or cfg.get("token", ""))
    tk.Entry(frm, textvariable=token_var, show="*", width=70).pack(fill="x")

    tk.Label(frm, text="官网仓库目录：", anchor="w").pack(fill="x", pady=(8, 0))
    dir_var = tk.StringVar(value=cfg.get("website_dir", str(WEBSITE_DIR)))
    row = tk.Frame(frm)
    row.pack(fill="x")
    tk.Entry(row, textvariable=dir_var, width=58).pack(side="left", fill="x", expand=True)
    tk.Button(row, text="浏览", command=browse_dir).pack(side="left", padx=4)

    tk.Label(frm, text="安装包 exe：", anchor="w").pack(fill="x", pady=(8, 0))
    exe_var = tk.StringVar(value=cfg.get("last_exe", ""))
    row = tk.Frame(frm)
    row.pack(fill="x")
    tk.Entry(row, textvariable=exe_var, width=58).pack(side="left", fill="x", expand=True)
    tk.Button(row, text="浏览", command=browse_exe).pack(side="left", padx=4)

    tk.Label(frm, text="新版本号（X.Y.Z）：", anchor="w").pack(fill="x", pady=(8, 0))
    ver_var = tk.StringVar(value=cfg.get("last_version", ""))
    tk.Entry(frm, textvariable=ver_var, width=30).pack(fill="x")

    tk.Label(frm, text="更新说明（可多行）：", anchor="w").pack(fill="x", pady=(8, 0))
    notes_txt = scrolledtext.ScrolledText(frm, height=5)
    notes_txt.pack(fill="x")

    manda_var = tk.BooleanVar(value=False)
    tk.Checkbutton(frm, text="强制更新（用户必须升，否则提示）",
                   variable=manda_var).pack(anchor="w", pady=(4, 0))

    log_box = scrolledtext.ScrolledText(frm, height=9, bg="#111", fg="#0f0")
    log_box.pack(fill="both", expand=True, pady=(8, 0))

    def log(msg):
        log_box.insert("end", msg + "\n")
        log_box.see("end")
        root.update_idletasks()

    def on_publish():
        tok = token_var.get().strip()
        # 把 token 存到仓库外安全位置，绝不写进仓库内的 config
        if tok:
            save_external_token(tok)
        cfg["website_dir"] = dir_var.get().strip()
        cfg["last_exe"] = exe_var.get().strip()
        cfg["last_version"] = ver_var.get().strip()
        save_config(cfg)
        btn.config(state="disabled")
        try:
            do_publish(
                # 必须用界面上刚输入的 tok（首次使用时 cfg["token"] 恒为空，
                # 用 cfg["token"] 会导致「粘贴了 PAT 仍报缺少令牌」，2026-09-10 修）
                token=tok, owner=cfg.get("owner", DEFAULT_OWNER),
                repo=cfg.get("repo", DEFAULT_REPO),
                website_dir=Path(cfg["website_dir"]),
                exe_path=Path(exe_var.get().strip()),
                version=ver_var.get().strip(),
                notes=notes_txt.get("1.0", "end").strip(),
                mandatory=manda_var.get(), log=log)
        finally:
            btn.config(state="normal")

    btn = tk.Button(frm, text="🚀 发布更新", bg="#2a7", fg="white",
                    height=2, command=on_publish)
    btn.pack(fill="x", pady=(8, 0))
    tk.Label(frm, text="首次使用需粘贴 PAT（仅存本地仓库外安全位置，绝不会进 git）。",
             fg="#888").pack()

    root.mainloop()


def run_cli() -> None:
    ap = argparse.ArgumentParser(description="KuAi 一键发布更新（命令行）")
    ap.add_argument("--exe", required=True, help="安装包 exe 路径")
    ap.add_argument("--version", required=True, help="新版本号 X.Y.Z")
    ap.add_argument("--notes", default="", help="更新说明")
    ap.add_argument("--token", default="", help="GitHub PAT（或用环境变量 GH_TOKEN）")
    ap.add_argument("--mandatory", action="store_true", help="强制更新")
    ap.add_argument("--owner", default=DEFAULT_OWNER)
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--website-dir", default=str(WEBSITE_DIR))
    args = ap.parse_args()

    cfg = load_config()
    token = (args.token or os.environ.get("GH_TOKEN")
             or read_external_token() or cfg.get("token", ""))
    ok = do_publish(
        token=token, owner=args.owner, repo=args.repo,
        website_dir=Path(args.website_dir), exe_path=Path(args.exe),
        version=args.version, notes=args.notes, mandatory=args.mandatory,
        log=print)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_cli()
    else:
        try:
            run_gui(load_config())
        except Exception:
            print("图形界面不可用，回退命令行。用法：")
            print('python publish_update.py --exe 路径 --version 1.2.0 '
                  '--notes "说明" --token ghp_xxx')
            sys.exit(2)
