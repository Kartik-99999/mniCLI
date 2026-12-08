"""Named, reusable team configuration profiles."""

import json
import re

from omnicli import security, settings, storage
from omnicli.paths import profiles_path

PROFILE_KEYS = tuple(settings.SCHEMA)
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")


class ProfileError(ValueError):
    pass


def _name(name):
    name = str(name or "").strip()
    if not _NAME_RE.match(name):
        raise ProfileError("profile names must be 1-48 letters, numbers, dots, underscores, or hyphens")
    return name


def load_all():
    path = profiles_path()
    if not path.exists():
        return {}
    try:
        text, _t, _s = security.safe_read_text(path, max_bytes=2_000_000, reject_symlinks=True, allow_missing=True)
        if not text.strip():
            return {}
        data = json.loads(text)
    except (OSError, ValueError, security.SecurityError) as ex:
        raise ProfileError("could not read profiles.json: {}".format(ex))
    if not isinstance(data, dict):
        raise ProfileError("profiles.json must contain a JSON object")
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def _save_all(data):
    path = profiles_path()
    security.atomic_write_json(path, data, mode=0o600, sort_keys=True, private_parent=True)


def save(name):
    name = _name(name)
    path = profiles_path()
    current_settings = settings.load()
    snapshot = {key: current_settings.get(key) for key in PROFILE_KEYS}
    security.ensure_private_dir(path.parent, mode=0o700)
    with security.file_lock(path):
        data = load_all()
        data[name] = snapshot
        _save_all(data)
        return data[name]


def get(name):
    name = _name(name)
    data = load_all()
    profile = data.get(name)
    if not isinstance(profile, dict):
        raise ProfileError("profile '{}' was not found; run `omnicli profiles list`".format(name))
    return {key: value for key, value in profile.items() if key in settings.SCHEMA}


def apply(name):
    values = get(name)
    validated = {}
    for key, value in values.items():
        if settings.SCHEMA[key][0] is dict:
            if value is not None and not isinstance(value, dict):
                raise ProfileError("invalid setting '{}' in profile '{}': expected object".format(key, name))
            clean_map = {}
            if isinstance(value, dict):
                for agent, setting in value.items():
                    try:
                        clean_map[str(agent)] = settings.coerce("{}.{}".format(key, agent), setting)
                    except settings.SettingsError as ex:
                        raise ProfileError("invalid setting '{}.{}' in profile '{}': {}".format(key, agent, name, ex))
            validated[key] = clean_map
        else:
            try:
                validated[key] = settings.coerce(key, value)
            except settings.SettingsError as ex:
                raise ProfileError("invalid setting '{}' in profile '{}': {}".format(key, name, ex))

    def _apply_tx(cfg_data):
        for key, val in validated.items():
            if val:
                cfg_data[key] = val
            elif settings.SCHEMA[key][0] is dict:
                cfg_data.pop(key, None)
            else:
                cfg_data[key] = val
        return validated

    return storage.update_json_locked(settings.settings_path(), _apply_tx)


def delete(name):
    name = _name(name)
    path = profiles_path()
    if not path.exists():
        return False
    with security.file_lock(path):
        data = load_all()
        if name not in data:
            return False
        del data[name]
        _save_all(data)
        return True
