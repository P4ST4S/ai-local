"""Validateur strict du frontmatter des skills (bibliothèque standard uniquement)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent / "skill.schema.json"

# Mots-clés reconnus dans skill.schema.json : tout autre mot-clé est rejeté.
META_KEYWORDS = frozenset({"$schema", "title", "description"})
VALIDATION_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "pattern",
        "items",
        "uniqueItems",
        "minItems",
        "enum",
        "minimum",
        "maximum",
    }
)
KNOWN_KEYWORDS = META_KEYWORDS | VALIDATION_KEYWORDS
SUPPORTED_TYPES = frozenset({"object", "array", "string", "integer"})


def load_schema(schema_path: Path = SCHEMA_PATH) -> dict:
    """Charge le schéma JSON depuis le disque."""
    with schema_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("Le schéma racine doit être un objet JSON.")
    return data


def _is_number(value: object) -> bool:
    """Vrai pour int/float, faux pour bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _canonical(value: object) -> str:
    """Représentation canonique distinguant notamment bool et int."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def validate_schema_definition(schema: object, path: str = "$") -> list[str]:
    """Vérifie qu'un schéma n'utilise que le sous-ensemble pris en charge."""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return [f"Le nœud de schéma {path} doit être un objet."]

    for key in schema:
        if key not in KNOWN_KEYWORDS:
            errors.append(f"Mot-clé de schéma inconnu : {path}.{key}")

    for meta_key in META_KEYWORDS:
        if meta_key in schema and not isinstance(schema[meta_key], str):
            errors.append(f"Le mot-clé {path}.{meta_key} doit être une chaîne.")

    if "type" in schema:
        schema_type = schema["type"]
        if not isinstance(schema_type, str) or schema_type not in SUPPORTED_TYPES:
            errors.append(f"Type de schéma non pris en charge à {path}.type : {schema_type!r}")

    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            errors.append(f"Le mot-clé {path}.properties doit être un objet.")
        else:
            for prop_name, prop_schema in props.items():
                if not isinstance(prop_name, str):
                    errors.append(f"Nom de propriété invalide dans {path}.properties : {prop_name!r}")
                else:
                    errors.extend(validate_schema_definition(prop_schema, f"{path}.properties.{prop_name}"))

    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or not all(isinstance(item, str) for item in req):
            errors.append(f"Le mot-clé {path}.required doit être une liste de chaînes.")

    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        errors.append(f"Le mot-clé {path}.additionalProperties doit être un booléen.")

    if "pattern" in schema:
        pattern = schema["pattern"]
        if not isinstance(pattern, str):
            errors.append(f"Le mot-clé {path}.pattern doit être une chaîne.")
        else:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"Expression régulière invalide à {path}.pattern : {exc}")

    if "items" in schema:
        errors.extend(validate_schema_definition(schema["items"], f"{path}.items"))

    if "uniqueItems" in schema and not isinstance(schema["uniqueItems"], bool):
        errors.append(f"Le mot-clé {path}.uniqueItems doit être un booléen.")

    if "minItems" in schema:
        min_items = schema["minItems"]
        if not isinstance(min_items, int) or isinstance(min_items, bool) or min_items < 0:
            errors.append(f"Le mot-clé {path}.minItems doit être un entier positif ou nul.")

    if "enum" in schema and not isinstance(schema["enum"], list):
        errors.append(f"Le mot-clé {path}.enum doit être une liste.")

    if "minimum" in schema and not _is_number(schema["minimum"]):
        errors.append(f"Le mot-clé {path}.minimum doit être un nombre.")

    if "maximum" in schema and not _is_number(schema["maximum"]):
        errors.append(f"Le mot-clé {path}.maximum doit être un nombre.")

    return errors


def parse_frontmatter(text: str) -> tuple[dict, str, list[str]]:
    """Extrait le frontmatter (`clé: <valeur JSON>`) et le corps d'un fichier skill."""
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return {}, "", ["Délimiteur d'ouverture '---' manquant en première ligne."]

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, "", ["Délimiteur de fermeture '---' manquant."]

    data: dict = {}
    for idx in range(1, end_idx):
        line_no = idx + 1
        line = lines[idx]
        if not line.strip():
            continue
        if ":" not in line:
            errors.append(f"Ligne de frontmatter invalide (ligne {line_no}) : ':' manquant.")
            continue
        raw_key, raw_value = line.split(":", 1)
        key = raw_key.strip()
        if not key:
            errors.append(f"Clé de frontmatter vide (ligne {line_no}).")
            continue
        if key in data:
            errors.append(f"Clé de frontmatter dupliquée : {key} (ligne {line_no}).")
            continue
        try:
            data[key] = json.loads(raw_value.strip())
        except json.JSONDecodeError as exc:
            errors.append(f"Valeur JSON invalide pour '{key}' (ligne {line_no}) : {exc.msg}.")

    body = "\n".join(lines[end_idx + 1 :])
    if not body.strip():
        errors.append("Le corps du skill est vide.")

    return data, body, errors


def _matches_type(value: object, expected: str) -> bool:
    """Vérifie le type JSON strict (un booléen n'est pas un entier)."""
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return False


def validate_value(value: object, schema: dict, path: str = "$") -> list[str]:
    """Valide une valeur selon les mots-clés pris en charge du schéma."""
    errors: list[str] = []

    expected_type = schema.get("type")
    if expected_type is not None and not _matches_type(value, expected_type):
        errors.append(f"Type invalide pour {path} : {type(value).__name__} (attendu : {expected_type}).")
        return errors

    if "enum" in schema:
        allowed_keys = {_canonical(option) for option in schema["enum"]}
        if _canonical(value) not in allowed_keys:
            errors.append(f"Valeur non autorisée pour {path} : {value!r} (attendu parmi {schema['enum']}).")

    if "pattern" in schema and isinstance(value, str):
        if re.fullmatch(schema["pattern"], value) is None:
            errors.append(f"Format invalide pour {path} : {value!r} ne correspond pas à {schema['pattern']!r}.")

    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:  # type: ignore[operator]
            errors.append(f"Valeur trop faible pour {path} : {value} (< {schema['minimum']}).")
        if "maximum" in schema and value > schema["maximum"]:  # type: ignore[operator]
            errors.append(f"Valeur trop élevée pour {path} : {value} (> {schema['maximum']}).")

    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req_key in schema.get("required", []):
            if req_key not in value:
                errors.append(f"Champ requis manquant : {path}.{req_key}.")
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append(f"Champ non autorisé : {path}.{key}.")
        for prop_name, prop_schema in props.items():
            if prop_name in value:
                errors.extend(validate_value(value[prop_name], prop_schema, f"{path}.{prop_name}"))

    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"Trop peu d'éléments dans {path} : {len(value)} (< {schema['minItems']}).")
        if schema.get("uniqueItems") is True:
            seen: set[str] = set()
            for idx, item in enumerate(value):
                item_key = _canonical(item)
                if item_key in seen:
                    errors.append(f"Élément dupliqué dans {path}[{idx}] : {item!r}.")
                else:
                    seen.add(item_key)
        if "items" in schema:
            for idx, item in enumerate(value):
                errors.extend(validate_value(item, schema["items"], f"{path}[{idx}]"))

    return errors


def validate_output_schema(output_schema: dict) -> list[str]:
    """Vérifie récursivement la structure stricte exigée pour output_schema."""
    errors = validate_schema_definition(output_schema, "output_schema")
    if output_schema.get("type") != "object":
        errors.append('output_schema.type doit être "object".')
    errors.extend(_check_output_node(output_schema, "output_schema", is_root=True))
    return errors


def _check_output_node(node: object, path: str, is_root: bool = False) -> list[str]:
    """Contrôle la cohérence d'un nœud : objets fermés, tableaux typés, feuilles typées."""
    if not isinstance(node, dict):
        return []  # déjà signalé par validate_schema_definition

    errors: list[str] = []
    node_type = node.get("type")
    if node_type is None and "enum" not in node and not is_root:
        errors.append(f"{path} doit déclarer type ou enum.")

    if is_root or node_type == "object":
        props = node.get("properties")
        if not isinstance(props, dict):
            errors.append(f"{path}.properties doit être un objet.")
        req = node.get("required")
        if not isinstance(req, list) or not all(isinstance(item, str) for item in req):
            errors.append(f"{path}.required doit être une liste de chaînes.")
        elif isinstance(props, dict):
            missing = [field for field in req if field not in props]
            if missing:
                errors.append(f"{path}.required contient des champs absents de properties : {missing}.")
        if node.get("additionalProperties") is not False:
            errors.append(f"{path}.additionalProperties doit être false.")
    else:
        for key in ("properties", "required", "additionalProperties"):
            if key in node:
                errors.append(f"{path}.{key} n'est permis que sur un objet.")

    if node_type == "array":
        if "items" not in node:
            errors.append(f"{path}.items est obligatoire pour un tableau.")
    elif "items" in node:
        errors.append(f"{path}.items n'est permis que sur un tableau.")

    props = node.get("properties")
    if isinstance(props, dict):
        for name, child in props.items():
            errors.extend(_check_output_node(child, f"{path}.properties.{name}"))
    if "items" in node:
        errors.extend(_check_output_node(node["items"], f"{path}.items"))

    return errors


def validate_skill_file(file_path: Path, schema: dict | None = None) -> list[str]:
    """Valide un fichier de skill complet et retourne la liste des raisons de rejet."""
    if schema is None:
        try:
            schema = load_schema()
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return [f"Impossible de charger le schéma : {exc}"]

    schema_errors = validate_schema_definition(schema)
    if schema_errors:
        return schema_errors

    try:
        content = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"Impossible de lire le fichier : {exc}"]

    data, _body, errors = parse_frontmatter(content)
    if errors:
        return errors

    errors.extend(validate_value(data, schema))

    name = data.get("name")
    if isinstance(name, str) and name != file_path.stem:
        errors.append(
            f"Le champ name ({name!r}) ne correspond pas au nom du fichier ({file_path.stem!r})."
        )

    output_schema = data.get("output_schema")
    if isinstance(output_schema, dict):
        errors.extend(validate_output_schema(output_schema))

    return errors


def main(argv: list[str] | None = None) -> int:
    """Point d'entrée CLI : affiche OK/REJET par fichier, retourne 1 si au moins un rejet."""
    args = sys.argv[1:] if argv is None else argv
    files = [Path(arg) for arg in args] if args else sorted(SCHEMA_PATH.parent.glob("*.md"))

    if not files:
        print("REJET : aucun fichier skill à valider.")
        return 1

    try:
        schema = load_schema()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"REJET schéma : {exc}")
        return 1

    schema_errors = validate_schema_definition(schema)
    if schema_errors:
        print(f"REJET {SCHEMA_PATH}")
        for err in schema_errors:
            print(f"  - {err}")
        return 1

    has_rejection = False
    for file_path in files:
        errors = validate_skill_file(file_path, schema)
        if not errors:
            print(f"OK    {file_path}")
        else:
            has_rejection = True
            print(f"REJET {file_path}")
            for err in errors:
                print(f"  - {err}")

    return 1 if has_rejection else 0


if __name__ == "__main__":
    sys.exit(main())
