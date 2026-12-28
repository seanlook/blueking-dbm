"""Render dbm-mock-fixtures.json templates with mock_values.json."""
import json
import os
import re
from typing import Any, Dict, Tuple

LOCAL_DEV = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_VALUES = os.path.join(LOCAL_DEV, "mock_values.json")
DEFAULT_TEMPLATES = os.path.join(LOCAL_DEV, "dbm-mock-fixtures.json")
PLACEHOLDER = re.compile(r"\{\{([\w.]+)\}\}")

OK = {"result": True, "code": 0, "message": "success", "data": {}}


def load_json(path: str) -> Dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def build_context(values: Dict) -> Dict:
    t = values["topology"]
    biz = values["identity"]["bk_biz_id"]
    cloud = values["identity"]["bk_cloud_id"]
    idle_set, mysql_set = t["idle_set_id"], t["mysql_set_id"]
    hosts = [{
        "bk_host_id": h["bk_host_id"],
        "bk_host_innerip": h["ip"],
        "bk_host_outerip": h["ip"],
        "bk_cloud_id": cloud,
        "bk_cloud_name": "直连区域",
        "bk_os_name": "Tencent linux release 1.2 (Final)",
        "bk_os_type": "linux",
        "bk_svr_device_cls_name": "D2-4-50-10",
        "bk_cpu": 16,
        "bk_mem": 32768,
        "bk_disk": 2000,
        "bk_agent_id": f'agent-{h["bk_host_id"]}',
        "bk_cloud_inst_id": "",
        "bk_idc_area": t["bk_idc_area"],
        "bk_idc_area_id": 5,
        "idc_city_id": t["idc_city_id"],
        "idc_city_name": t["idc_city_name"],
        "idc_id": 1,
        "idc_name": t["idc_name"],
        "rack": t["rack"],
        "rack_id": "104599",
        "sub_zone": "上海-宝信",
        "sub_zone_id": "154",
        "net_device_id": "",
        "bk_state": "正常",
    } for h in values["hosts"]]
    relations = [{
        "bk_host_id": h["bk_host_id"],
        "bk_biz_id": biz,
        "bk_set_id": idle_set,
        "bk_module_id": t["idle_module_id"],
    } for h in values["hosts"]]
    topo_info = [{"host": host, "topo": [
        {"bk_inst_id": idle_set, "bk_inst_name": "空闲机池", "bk_obj_id": "set"},
        {"bk_inst_id": t["idle_module_id"], "bk_inst_name": "空闲机", "bk_obj_id": "module"},
    ]} for host in hosts]
    biz_list = values.get("businesses") or [
        {"bk_biz_id": biz, "bk_biz_name": "demo", "db_app_abbr": "demo"}
    ]
    # 补齐 DBM manage_biz 读取的 CC 业务字段，避免 KeyError
    biz_info = [
        {
            "language": "zh-cn",
            "time_zone": "Asia/Shanghai",
            "bk_biz_maintainer": "admin",
            **biz,
        }
        for biz in biz_list
    ]
    return {
        "identity": values["identity"],
        "topology": t,
        "job": values["job"],
        "shield": values["shield"],
        "repo": values["repo"],
        "ansible": values["ansible"],
        "hosts": {
            "0": {"ip": hosts[0]["bk_host_innerip"]} if hosts else {},
            "info": hosts,
            "count": len(hosts),
            "relations": relations,
            "topo_info": topo_info,
            "relation_read": {"count": len(hosts), "data": [
                dict(r, bk_set_name="空闲机池", bk_module_name="空闲机") for r in relations
            ]},
        },
        "topo": {
            "tree": [
                {"bk_inst_id": idle_set, "bk_inst_name": "空闲机池", "bk_obj_id": "set", "child": [
                    {"bk_inst_id": t["idle_module_id"], "bk_inst_name": "空闲机", "bk_obj_id": "module"},
                    {"bk_inst_id": t["fault_module_id"], "bk_inst_name": "故障机", "bk_obj_id": "module"},
                    {"bk_inst_id": t["recycle_module_id"], "bk_inst_name": "待回收", "bk_obj_id": "module"},
                ]},
                {"bk_inst_id": mysql_set, "bk_inst_name": "MySQL集群", "bk_obj_id": "set", "child": [
                    {"bk_inst_id": t["mysql_module_id"], "bk_inst_name": "MySQL", "bk_obj_id": "module"},
                ]},
            ],
            "internal_module": {
                "bk_set_id": idle_set,
                "bk_set_name": "空闲机池",
                "module": [
                    {"bk_module_id": t["idle_module_id"], "bk_set_id": idle_set,
                     "bk_module_name": "空闲机", "default": 1},
                    {"bk_module_id": t["fault_module_id"], "bk_set_id": idle_set,
                     "bk_module_name": "故障机", "default": 2},
                    {"bk_module_id": t["recycle_module_id"], "bk_set_id": idle_set,
                     "bk_module_name": "待回收", "default": 3},
                ],
            },
        },
        "businesses": {"count": len(biz_info), "info": biz_info},
    }


def render(values: Dict, templates: Dict) -> Dict[str, Dict]:
    """Return final { 'METHOD /prefix/path': full_response } map."""
    ctx = build_context(values)

    def get(path: str) -> Any:
        cur = ctx
        for part in path.split("."):
            cur = cur[part]
        return cur

    def sub(node: Any) -> Any:
        if isinstance(node, str):
            m = PLACEHOLDER.fullmatch(node)
            return get(m.group(1)) if m else PLACEHOLDER.sub(lambda x: str(get(x.group(1))), node)
        if isinstance(node, dict):
            return {k: sub(v) for k, v in node.items()}
        if isinstance(node, list):
            return [sub(x) for x in node]
        return node

    routes: Dict[str, Dict] = {}
    for comp in templates["components"].values():
        for key, resp in comp.get("routes", {}).items():
            routes[key] = sub(resp)
    for key, override in values.get("overrides", {}).items():
        routes.setdefault(key, dict(OK))
        routes[key]["data"] = override.get("data", override)
    return routes


def normalize_path(path: str) -> str:
    return re.sub(r"/+", "/", path)


def compile_route(key: str) -> Tuple[str, Any, Any]:
    """Compile 'METHOD /prefix/{param}/...' into (method, exact_or_none, regex_or_none)."""
    method, path = key.split(" ", 1)
    path = normalize_path(path)
    if "{" not in path:
        return method, path, None
    parts = re.split(r"(\{[^}]+\})", path)
    pattern = "^" + "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts) + "$"
    return method, None, re.compile(pattern)


class RouteTable:
    def __init__(self, routes: Dict[str, Dict]):
        self.exact: Dict[Tuple[str, str], Dict] = {}
        self.patterns: list = []
        for key, resp in routes.items():
            method, exact, regex = compile_route(key)
            if exact is not None:
                self.exact[(method, exact)] = resp
            else:
                self.patterns.append((method, regex, resp))

    def lookup(self, method: str, path: str) -> Dict | None:
        path = normalize_path(path)
        resp = self.exact.get((method, path))
        if resp is not None:
            return resp
        for m, regex, resp in self.patterns:
            if m == method and regex.match(path):
                return resp
        return None


def load(values_path: str = None, templates_path: str = None) -> Tuple[Dict, RouteTable]:
    values = load_json(values_path or os.getenv("MOCK_VALUES", DEFAULT_VALUES))
    templates = load_json(templates_path or os.getenv("MOCK_TEMPLATES", DEFAULT_TEMPLATES))
    return values, RouteTable(render(values, templates))
