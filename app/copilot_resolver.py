from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib import request as urlrequest
from urllib.error import URLError

from .models import CopilotInfo, CopilotOperatorInfo, CopilotSetItem


PRTS_PLUS_API = "https://prts.maa.plus/copilot/get/{id}"
PRTS_PLUS_SET_API = "https://prts.maa.plus/set/get?id={id}"

PRTS_PLUS_SET_PATTERNS = [
    re.compile(r"^prts://s(\d+)\b", re.IGNORECASE),
    re.compile(r"^maa://(\d+)s\b", re.IGNORECASE),
    re.compile(r"^(?:prts|maa)://set/(\d+)\b", re.IGNORECASE),
    re.compile(r"(?:prts\.(?:maa\.)?plus|zoot\.plus)/(?:set|copilot/set|sets?)/(\d+)", re.IGNORECASE),
    re.compile(r"(?:prts\.(?:maa\.)?plus|zoot\.plus)/set/get\?id=(\d+)", re.IGNORECASE),
    re.compile(r"(?:prts\.(?:maa\.)?plus|zoot\.plus)/[^#]*[?&]set=(\d+)", re.IGNORECASE),
]

PRTS_PLUS_URL_PATTERNS = [
    re.compile(r"^(?:prts|maa)://(\d+)\b", re.IGNORECASE),
    re.compile(r"(?:prts\.(?:maa\.)?plus|zoot\.plus)/(?:copilot|copilot/operation|copilots?|id)/(\d+)", re.IGNORECASE),
    re.compile(r"(?:prts\.(?:maa\.)?plus|zoot\.plus)/[^#]*[?&]id=(\d+)", re.IGNORECASE),
    re.compile(r"copilot[_-]?id[=:](\d+)", re.IGNORECASE),
    re.compile(r"^\s*(\d{1,9})\s*$"),
]

_BATTLE_DATA_CACHE: dict[Path, dict[str, tuple[str, int]]] = {}

_LOC_CLEANUP_TYPES = {
    "skill", "技能",
    "retreat", "撤退",
    "bullettime", "子弹时间",
    "skillusage", "技能用法",
}
_CLICK_TYPES = {"click", "点击"}


class CopilotResolveError(RuntimeError):
    """Raised when a copilot code cannot be resolved into a usable file."""


def extract_copilot_set_id(code: str) -> int | None:
    text = (code or "").strip()
    if not text:
        return None
    for pattern in PRTS_PLUS_SET_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                return int(match.group(1))
            except (TypeError, ValueError):
                continue
    return None


def extract_copilot_id(code: str) -> int | None:
    text = (code or "").strip()
    if not text or extract_copilot_set_id(text) is not None:
        return None
    for pattern in PRTS_PLUS_URL_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                return int(match.group(1))
            except (TypeError, ValueError):
                continue
    return None


def is_online_copilot_ref(code: str) -> bool:
    return extract_copilot_set_id(code) is not None or extract_copilot_id(code) is not None


def _load_operator_table(resource_dirs: list[Path] | None = None) -> dict[str, tuple[str, int]]:
    merged: dict[str, tuple[str, int]] = {}
    for res_dir in resource_dirs or []:
        battle_file = res_dir / "battle_data.json"
        if not battle_file.is_file():
            continue
        cached = _BATTLE_DATA_CACHE.get(battle_file)
        if cached is None:
            cached = {}
            try:
                raw = json.loads(battle_file.read_text(encoding="utf-8"))
                chars = raw.get("chars") if isinstance(raw, dict) else {}
                if isinstance(chars, dict):
                    for cid, info in chars.items():
                        if not isinstance(info, dict):
                            continue
                        rarity = info.get("rarity")
                        if not isinstance(rarity, int):
                            continue
                        for key in ("name", "name_en", "name_jp", "name_kr", "name_tw"):
                            val = info.get(key)
                            if isinstance(val, str) and val.strip():
                                prev = cached.get(val.strip())
                                # Keep highest rarity entry for multi-form names (e.g. Amiya)
                                if prev is None or rarity > prev[1]:
                                    cached[val.strip()] = (str(cid), rarity)
            except (OSError, json.JSONDecodeError):
                cached = {}
            _BATTLE_DATA_CACHE[battle_file] = cached
        merged.update(cached)
    return merged


def sanitize_copilot_data(
    data: dict[str, Any],
    resource_dirs: list[Path] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Normalize copilot JSON fields using the same compatibility rules as MAA Windows GUI."""
    if not isinstance(data, dict) or data.get("type") == "SSS":
        return data, False

    changed = False
    oper_table = _load_operator_table(resource_dirs)

    def _fix_oper(oper: Any) -> None:
        nonlocal changed
        if not isinstance(oper, dict):
            return
        name = _str(oper.get("name")).strip()
        skill = oper.get("skill")
        skill_int = int(skill) if isinstance(skill, int) and not isinstance(skill, bool) else 0
        if name and name in oper_table:
            cid, rarity = oper_table[name]
            if (
                (skill_int == 3 and rarity < 6 and cid != "char_002_amiya")
                or (skill_int == 2 and rarity < 4)
                or (skill_int == 1 and rarity < 3)
            ):
                oper["skill"] = 0
                skill_int = 0
                changed = True

        req = oper.get("requirements")
        req_dict = req if isinstance(req, dict) else None
        skill_elite = max(0, skill_int - 1)
        skill_level = req_dict.get("skill_level") if req_dict else 0
        if not isinstance(skill_level, int) or isinstance(skill_level, bool):
            skill_level = 0
        if skill_level > 7:
            skill_level_elite = 2
        elif skill_level > 4:
            skill_level_elite = 1
        else:
            skill_level_elite = 0
        module = req_dict.get("module") if req_dict else None
        module_elite = 2 if isinstance(module, int) and not isinstance(module, bool) and module > 0 else 0
        elite_req = max(skill_elite, skill_level_elite, module_elite)

        if elite_req > 0:
            if req_dict is None:
                oper["requirements"] = {"elite": elite_req}
                changed = True
            else:
                cur_elite = req_dict.get("elite")
                if not isinstance(cur_elite, int) or isinstance(cur_elite, bool) or cur_elite < elite_req:
                    req_dict["elite"] = elite_req
                    changed = True

    opers_raw = data.get("opers")
    if isinstance(opers_raw, list):
        for oper in opers_raw:
            _fix_oper(oper)

    groups_raw = data.get("groups")
    if isinstance(groups_raw, list):
        for group in groups_raw:
            if isinstance(group, dict) and isinstance(group.get("opers"), list):
                for oper in group["opers"]:
                    _fix_oper(oper)

    actions_raw = data.get("actions")
    if isinstance(actions_raw, list):
        for action in actions_raw:
            if not isinstance(action, dict):
                continue
            atype = _str(action.get("type") or "Deploy").strip().lower()
            if atype in _LOC_CLEANUP_TYPES:
                if action.get("location") is not None and (action.get("name") is not None or action.get("role") is not None):
                    action.pop("name", None)
                    action.pop("role", None)
                    changed = True
            elif atype in _CLICK_TYPES:
                if action.get("rect") is not None and action.get("location") is not None:
                    action.pop("location", None)
                    changed = True

    return data, changed


def ensure_sanitized_copilot_file(
    path: Path,
    *,
    cache_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
) -> Path:
    """Validate and auto-fix known MaaCore-rejected fields in a copilot JSON file."""
    if not path.is_file():
        return path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return path
    if not isinstance(data, dict):
        return path
    sanitized, changed = sanitize_copilot_data(data, resource_dirs=resource_dirs)
    if not changed:
        return path
    text = json.dumps(sanitized, ensure_ascii=False, indent=2)
    in_core_resource = any(
        res_dir.resolve() in path.resolve().parents
        for res_dir in (resource_dirs or [])
        if res_dir.exists()
    )
    if not in_core_resource or cache_dir is None:
        try:
            path.write_text(text, encoding="utf-8")
            return path
        except OSError:
            if cache_dir is None:
                return path
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        out = cache_dir / f"sanitized-{path.name}"
        out.write_text(text, encoding="utf-8")
        return out
    except OSError:
        return path


def resolve_stage_code(stage_name: str, resource_dirs: list[Path] | None = None) -> str:
    sid = (stage_name or "").strip()
    if not sid:
        return ""
    for res_dir in resource_dirs or []:
        tile_dir = res_dir / "Arknights-Tile-Pos"
        if not tile_dir.is_dir():
            continue
        for candidate in [tile_dir / f"{sid}.json", *sorted(tile_dir.glob(f"{sid}-*.json"))]:
            if not candidate.is_file():
                continue
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and isinstance(data.get("code"), str) and data["code"].strip():
                return data["code"].strip()
    return ""


def resolve(code: str, cache_dir: Path, resource_dirs: list[Path] | None = None) -> tuple[Path, CopilotInfo]:
    """Resolve a single mystery code or local path to a sanitized JSON file + extracted metadata."""
    raw = (code or "").strip()
    if not raw:
        raise CopilotResolveError("作业路径或神秘代码不能为空。")
    copilot_id = extract_copilot_id(raw)
    if copilot_id is not None:
        path = _download_copilot(copilot_id, cache_dir, resource_dirs=resource_dirs)
        info = _parse_copilot_metadata(path, resource_dirs=resource_dirs)
        info.source = "prts.plus"
        info.upstream_id = copilot_id
        return path, info
    candidate = Path(raw)
    if not candidate.exists():
        raise CopilotResolveError(f"作业文件不存在：{raw}")
    clean_path = ensure_sanitized_copilot_file(candidate, cache_dir=cache_dir, resource_dirs=resource_dirs)
    info = _parse_copilot_metadata(clean_path, resource_dirs=resource_dirs)
    info.source = "local"
    return clean_path, info


def _expand_difficulty_items(path: Path, info: CopilotInfo, fallback_id: int | str) -> list[CopilotSetItem]:
    stage_code = info.stage_code or info.title or info.stage_name or str(fallback_id)
    diff = int(info.difficulty or 0)
    if diff == 2:
        return [CopilotSetItem(path=str(path), stage_code=stage_code, is_raid=True, info=info)]
    if diff == 3:
        return [
            CopilotSetItem(path=str(path), stage_code=stage_code, is_raid=False, info=info),
            CopilotSetItem(path=str(path), stage_code=stage_code, is_raid=True, info=info),
        ]
    return [CopilotSetItem(path=str(path), stage_code=stage_code, is_raid=False, info=info)]


def resolve_entry(code: str, cache_dir: Path, resource_dirs: list[Path] | None = None) -> dict[str, Any]:
    """Resolve either a single copilot code/file or a prts.plus copilot set."""
    raw = (code or "").strip()
    if not raw:
        raise CopilotResolveError("作业路径或神秘代码不能为空。")
    set_id = extract_copilot_set_id(raw)
    if set_id is not None:
        set_data = _fetch_copilot_set(set_id)
        copilot_ids = set_data.get("copilot_ids") or []
        if not isinstance(copilot_ids, list) or not copilot_ids:
            raise CopilotResolveError(f"作业集 #{set_id} 中没有可用作业。")
        items: list[CopilotSetItem] = []
        for cid in copilot_ids:
            try:
                num_id = int(cid)
            except (TypeError, ValueError):
                continue
            path = _download_copilot(num_id, cache_dir, resource_dirs=resource_dirs)
            info = _parse_copilot_metadata(path, resource_dirs=resource_dirs)
            info.source = "prts.plus"
            info.upstream_id = num_id
            items.extend(_expand_difficulty_items(path, info, num_id))
        if not items:
            raise CopilotResolveError(f"作业集 #{set_id} 未解析到有效作业。")
        return {
            "is_set": True,
            "set_id": set_id,
            "set_name": _str(set_data.get("name")),
            "set_description": _str(set_data.get("description")),
            "items": items,
        }
    path, info = resolve(raw, cache_dir, resource_dirs=resource_dirs)
    return {
        "is_set": False,
        "path": str(path),
        "info": info,
    }


def _fetch_json(url: str) -> dict[str, Any]:
    req = urlrequest.Request(url, headers={"User-Agent": "maa-web-control/1.0"})
    try:
        with urlrequest.urlopen(req, timeout=15) as response:
            payload_bytes = response.read()
    except URLError as exc:
        raise CopilotResolveError(f"作业站请求失败：{exc.reason}") from exc
    except Exception as exc:
        raise CopilotResolveError(f"作业站请求出错：{exc}") from exc
    try:
        wrapper = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CopilotResolveError("作业站返回非 JSON 数据。") from exc
    if not isinstance(wrapper, dict):
        raise CopilotResolveError("作业站返回根节点不是对象。")
    return wrapper


def _fetch_copilot_set(set_id: int) -> dict[str, Any]:
    wrapper = _fetch_json(PRTS_PLUS_SET_API.format(id=set_id))
    status_code = wrapper.get("status_code")
    if status_code is not None and int(status_code) != 200:
        msg = wrapper.get("message") or f"status_code={status_code}"
        raise CopilotResolveError(f"作业集 #{set_id} 拉取失败：{msg}")
    data = wrapper.get("data")
    if not isinstance(data, dict):
        raise CopilotResolveError("作业站返回缺少 data 字段。")
    return data


def _download_copilot(
    copilot_id: int,
    cache_dir: Path,
    resource_dirs: list[Path] | None = None,
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"maa-prts-{copilot_id}.json"
    if target.exists() and target.stat().st_size > 0:
        return ensure_sanitized_copilot_file(target, cache_dir=cache_dir, resource_dirs=resource_dirs)
    wrapper = _fetch_json(PRTS_PLUS_API.format(id=copilot_id))
    status_code = wrapper.get("status_code")
    if status_code is not None and int(status_code) != 200:
        msg = wrapper.get("message") or f"status_code={status_code}"
        raise CopilotResolveError(f"作业 #{copilot_id} 拉取失败：{msg}")
    data = wrapper.get("data")
    if not isinstance(data, dict):
        raise CopilotResolveError("作业站返回缺少 data 字段。")
    content = data.get("content")
    if isinstance(content, str):
        if not content.strip():
            raise CopilotResolveError(f"作业 #{copilot_id} 内容为空。")
        try:
            copilot_json = json.loads(content)
        except json.JSONDecodeError as exc:
            raise CopilotResolveError(f"作业 #{copilot_id} 内容不是合法 JSON。") from exc
    elif isinstance(content, dict):
        copilot_json = content
    else:
        raise CopilotResolveError(f"作业 #{copilot_id} content 字段类型未知。")
    if isinstance(copilot_json, dict):
        copilot_json, _ = sanitize_copilot_data(copilot_json, resource_dirs=resource_dirs)
    target.write_text(
        json.dumps(copilot_json, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    sidecar_payload: dict[str, Any] = {"id": copilot_id}
    if isinstance(data.get("rating_level"), int):
        sidecar_payload["rating_level"] = data["rating_level"]
    if isinstance(data.get("uploader"), str):
        sidecar_payload["uploader"] = data["uploader"]
    if isinstance(copilot_json, dict) and isinstance(copilot_json.get("stage_name"), str):
        sidecar_payload["stage_name"] = copilot_json["stage_name"]
    if len(sidecar_payload) > 1:
        target.with_suffix(".meta.json").write_text(
            json.dumps(sidecar_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return target


def _parse_copilot_metadata(path: Path, resource_dirs: list[Path] | None = None) -> CopilotInfo:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CopilotResolveError(f"无法读取作业文件：{exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CopilotResolveError(f"作业文件不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise CopilotResolveError("作业文件根节点不是对象。")
    info = CopilotInfo()
    info.stage_name = _str(data.get("stage_name"))
    info.stage_code = resolve_stage_code(info.stage_name, resource_dirs)
    doc = data.get("doc") if isinstance(data.get("doc"), dict) else {}
    info.title = _str(doc.get("title"))
    info.details = _str(doc.get("details"))
    minimum_required = _str(data.get("minimum_required"))
    info.minimum_required = minimum_required
    if isinstance(data.get("difficulty"), int):
        info.difficulty = int(data["difficulty"])
    opers_raw = data.get("opers")
    if isinstance(opers_raw, list):
        opers: list[CopilotOperatorInfo] = []
        for item in opers_raw:
            if isinstance(item, dict):
                name = _str(item.get("name"))
                skill = item.get("skill")
                opers.append(CopilotOperatorInfo(
                    name=name,
                    skill=int(skill) if isinstance(skill, int) else 1,
                ))
        info.opers = opers
    if isinstance(data.get("groups"), list):
        info.group_count = sum(1 for item in data["groups"] if isinstance(item, dict))
    if isinstance(data.get("actions"), list):
        info.action_count = sum(1 for item in data["actions"] if isinstance(item, dict))
    sidecar = path.with_suffix(".meta.json")
    if sidecar.exists():
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            meta = {}
        if isinstance(meta, dict):
            if isinstance(meta.get("rating_level"), int):
                info.rating_level = int(meta["rating_level"])
            info.uploader = _str(meta.get("uploader"))
            if not info.stage_name:
                info.stage_name = _str(meta.get("stage_name"))
                info.stage_code = resolve_stage_code(info.stage_name, resource_dirs)
    return info


def _str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)
