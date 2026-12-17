"""DNS-pinned Ollama adapter for the private Workset worker only."""
import http.client
import json
import socket
from urllib.error import URLError

from core.semantic.workset_llm import LIFECYCLES, PRIVACY, RELATIONS, taxonomy

HOST = "ai.home.arpa"
ENDPOINT = f"http://{HOST}:11434/v1"
MODEL = "qwen3.5:4b"


def schema(file_id):
    catalog = taxonomy()

    def choices(values):
        return {"type": "string", "enum": sorted(values)}

    fields = {
        "file_id": {"type": "integer", "enum": [file_id]},
        "abstained": {"type": "boolean"},
        "category_code": choices(x["code"] for x in catalog["categories"]),
        "family_code": choices(x["code"] for x in catalog["families"]),
        "lifecycle": choices(LIFECYCLES),
        "privacy_advice": choices(PRIVACY),
        "confidence": choices({"low", "medium", "high"}),
        "relation_kind": choices(RELATIONS),
        "related_file_ids": {"type": "array", "items": {"type": "integer"}},
        "reason": {"type": "string", "maxLength": 600},
    }
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def checked_content(content, contract):
    try:
        value = json.loads(content)
    except (ValueError, TypeError):
        return "{}"
    fields = contract["properties"]
    if not isinstance(value, dict) or value.keys() != fields.keys():
        return "{}"
    types = {"integer": int, "string": str, "boolean": bool, "array": list}
    for key, rule in fields.items():
        item = value[key]
        if type(item) is not types[rule["type"]]:
            return "{}"
        if "enum" in rule and item not in rule["enum"]:
            return "{}"
    if len(value["reason"]) > 600 or value["related_file_ids"] or value["relation_kind"] != "none":
        # The single-document prompt supplies no verified relationship targets.
        return "{}"
    return content


class WorksetOllama:
    provider_id = "openai-compatible-local-v1"

    def __init__(self, file_id, timeout_seconds, expected_ip):
        import ipaddress
        ip = ipaddress.IPv4Address(expected_ip)
        if not any(ip in ipaddress.ip_network(net) for net in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise ValueError("Workset requires a private IPv4 address")
        if not 1 <= timeout_seconds <= 3600:
            raise ValueError("Invalid timeout")
        self.ip, self.timeout, self.file_id = str(ip), timeout_seconds, file_id

    def generate(self, request):
        contract = schema(self.file_id)
        body = json.dumps({
            "model": request.model, "temperature": 0, "reasoning_effort": "none",
            "max_tokens": 1024, "stream": False,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "workset", "strict": True, "schema": contract}},
            "messages": [
                {"role": "system", "content": request.system_prompt +
                 " Geen geverifieerde relaties: relation_kind is none en related_file_ids is leeg."},
                {"role": "user", "content": request.user_prompt}],
        }).encode()
        # Pin the checked IP for the socket and Host header. Never follow redirects or proxies.
        conn = http.client.HTTPConnection(self.ip, 11434, timeout=self.timeout)
        try:
            if set(socket.gethostbyname_ex(HOST)[2]) != {self.ip}:
                raise URLError("Unexpected Workset DNS address")
            conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise URLError(f"Ollama HTTP {response.status}")
            data = json.loads(response.read(262144))
        except OSError as exc:
            raise URLError("Workset inference unavailable") from exc
        finally:
            conn.close()
        choice = data["choices"][0]
        content = choice["message"]["content"] if choice.get("finish_reason") == "stop" else "{}"
        return {"content": checked_content(content, contract), "model": request.model,
                "usage": data.get("usage") or {}}
