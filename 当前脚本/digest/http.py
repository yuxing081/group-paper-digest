"""Bounded HTTPS transport. Errors never contain URLs, credentials or response bodies."""
import ipaddress
import json
import socket
import time
from urllib.parse import urljoin, urlsplit
import requests
from .domain import SourceError

def validate_remote_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.port not in {None, 443}:
            raise SourceError("unsafe_url", "仅允许公网HTTPS地址")
        for entry in socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM):
            if not ipaddress.ip_address(entry[4][0]).is_global:
                raise SourceError("unsafe_url", "不允许请求本机或内网地址")
    except (ValueError, socket.gaierror):
        raise SourceError("connection_error", "无法解析远程地址") from None

class SafeHttpClient:
    def __init__(self, *, ca_bundle: str = "", delay: float = 0.2, session=None, direct_hosts=()):
        self.session = session or requests.Session()
        self.direct_hosts = frozenset(str(host).strip().lower() for host in direct_hosts if str(host).strip())
        self.direct_session = requests.Session() if self.direct_hosts else None
        if self.direct_session is not None:
            self.direct_session.trust_env = False
        self.verify = ca_bundle or True
        self.delay = max(delay, 0)
        self.requests_count = 0

    def _request(self, method, url, *, params=None, headers=None, json_data=None, max_bytes=10_000_000):
        original_host = urlsplit(url).hostname
        credential_headers = any(key.lower() in {"authorization", "x-els-apikey", "x-els-insttoken"} for key in (headers or {}))
        credential_query = any(key.lower() in {"api_key", "apikey", "key", "token"} for key in (params or {}))
        credentials_present = credential_headers or credential_query
        try:
            for hop in range(4):
                validate_remote_url(url)
                if self.delay:
                    time.sleep(self.delay)
                self.requests_count += 1
                session = self.direct_session if urlsplit(url).hostname in self.direct_hosts else self.session
                response = session.request(method, url, params=params, headers=headers, json=json_data,
                                                timeout=(10, 60), verify=self.verify, allow_redirects=False, stream=True)
                with response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        # Credentials must never follow a redirect to another origin.
                        target = urljoin(url, response.headers.get("Location", ""))
                        cross_origin = urlsplit(target).hostname != original_host
                        if method != "GET" or (cross_origin and credentials_present):
                            raise SourceError("redirect_blocked", "远程跳转需要重新核验")
                        if cross_origin:
                            headers = {}
                        url, params = target, None
                        continue
                    code = response.status_code
                    if code >= 400:
                        kind = {400: "invalid_query", 401: "authentication_error", 403: "permission_denied", 404: "not_found", 429: "rate_limited"}.get(code, "provider_error")
                        raise SourceError(kind, "远程接口未成功返回", status_code=code)
                    if code != 200:
                        raise SourceError("provider_error", "接口返回了非预期状态", status_code=code)
                    size = 0
                    chunks = []
                    for chunk in response.iter_content(chunk_size=65536):
                        size += len(chunk)
                        if size > max_bytes:
                            raise SourceError("response_too_large", "返回内容超过大小上限")
                        chunks.append(chunk)
                    return b"".join(chunks)
            raise SourceError("redirect_blocked", "远程跳转次数过多")
        except requests.exceptions.SSLError:
            raise SourceError("tls_error", "TLS连接失败，请检查握手、代理或证书配置") from None
        except requests.exceptions.Timeout:
            raise SourceError("timeout", "远程接口超时") from None
        except requests.exceptions.RequestException:
            raise SourceError("connection_error", "远程接口连接失败") from None

    def get_bytes(self, url, *, params=None, headers=None, max_bytes=20_000_000):
        return self._request("GET", url, params=params, headers=headers, max_bytes=max_bytes)

    def get_json(self, url, *, params=None, headers=None):
        try:
            data = json.loads(self.get_bytes(url, params=params, headers=headers, max_bytes=10_000_000))
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, UnicodeError):
            raise SourceError("parse_error", "接口未返回有效JSON对象") from None

    def post_json(self, url, *, data, headers=None):
        try:
            result = json.loads(self._request("POST", url, headers=headers, json_data=data))
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except (ValueError, UnicodeError):
            raise SourceError("parse_error", "接口未返回有效JSON对象") from None
