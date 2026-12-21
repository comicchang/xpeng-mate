"""Offline checks for the Grafana dashboards under ``grafana/``.

No Grafana process is started. Three properties are pinned:

**The JSON is a dashboard.** Each file parses, carries the top-level keys
Grafana needs to load it (``uid``, ``title``, ``schemaVersion``, ``panels``), and
every panel has a type, a grid position, a datasource placeholder and at least
one target with SQL. The four dashboards keep distinct ``uid`` values, so
provisioning cannot silently overwrite one with another.

**The SQL names what storage writes.** The table and column lists are *not*
copied into this file. They are re-extracted from the ``SCHEMA`` string in
``src/xpengmate/storage.py`` every run. Each panel's SQL is then checked against
that set: a referenced table must exist, a qualified column must exist on the
table its alias points to, and every bare identifier must be a column of one of
the referenced tables, a keyword, a function call, or an alias the query defines
itself. Renaming a column or table in ``storage.py`` therefore turns this file
red, which is the point: a dashboard that quietly reads a column that no longer
exists would render empty panels and no error.

The detector is itself tested. :class:`SchemaDetectorTests` rewrites a copy of
the storage source with one column and one table renamed and asserts that the
same dashboard SQL is now reported. A checker that passes everything would pass
the real-schema test too, so the mutation test is what shows it can fail.

**The provisioning file is well-formed.** There is no YAML parser in the
dependency set, so :class:`ProvisioningFileTests` checks the subset Grafana's
file provider uses: an ``apiVersion`` line, a ``providers`` list whose items carry
the required keys with the right scalar types, and consistent two-space
indentation with no tabs.
"""

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STORAGE_PY = REPO / "src" / "xpengmate" / "storage.py"
DASH_DIR = REPO / "grafana" / "dashboards"
PROVISIONING_YML = REPO / "grafana" / "provisioning" / "dashboards.yml"
DATASOURCES_YML = REPO / "grafana" / "provisioning" / "datasources.yml"

EXPECTED_DASHBOARDS = {
    "overview",
    "drives",
    "charges",
    "states",
    "vampire-drain",
    "battery-health",
    "charging-stats",
}
DS_PLACEHOLDER = "xpeng-postgres"
DASHBOARD_PANEL_TYPES = {"stat", "timeseries", "table"}

# Words that can appear bare in the SQL dashboards use. Function calls are
# recognised separately by the ``(`` that follows them, so they are not listed.
SQL_KEYWORDS = {
    "SELECT", "FROM", "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "ON",
    "AND", "OR", "NOT", "NULL", "IS", "IN", "AS", "GROUP", "BY", "ORDER", "LIMIT",
    "ASC", "DESC", "CASE", "WHEN", "THEN", "ELSE", "END", "DISTINCT", "OVER",
    "PARTITION", "BETWEEN", "LIKE", "HAVING", "UNION", "ALL", "TRUE", "FALSE",
}

# First words of table-level constraint lines inside CREATE TABLE bodies.
TABLE_CONSTRAINTS = {"PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT"}

# Identifiers: must start with a letter or underscore, so ``1000.0`` is a number.
_IDENT = r"[A-Za-z_]\w*"


def parse_schema(storage_source):
    """Return ``{table: {column, ...}}`` from the ``SCHEMA`` string in storage.py.

    Reads the literal text rather than importing the module, so the check does
    not depend on the package being importable and sees exactly what is in the
    file.
    """
    block = re.search(r'^SCHEMA = """(.*?)"""', storage_source, re.S | re.M)
    if block is None:
        raise AssertionError("SCHEMA = \"\"\"...\"\"\" block not found in storage.py")
    tables = {}
    for match in re.finditer(
            r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", block.group(1), re.S):
        columns = set()
        for raw in match.group(2).splitlines():
            line = raw.split("--", 1)[0].strip().rstrip(",").strip()
            if not line:
                continue
            first = line.split()[0]
            if first.upper() in TABLE_CONSTRAINTS:
                continue
            columns.add(first)
        tables[match.group(1)] = columns
    return tables


def clean_sql(sql):
    """Blank out Grafana macros, literals and quoted identifiers.

    ``${vin:sqlstring}`` and ``$__timeFilter``-style tokens become ``0``; string
    literals become ``''``; double-quoted aliases are dropped. What is left is
    plain SQL whose identifiers can be checked.
    """
    s = re.sub(r"\$\{[^}]*\}", "0", sql)
    s = re.sub(r"\$\w+", "0", s)
    s = re.sub(r"'(?:[^']|'')*'", "''", s)
    s = re.sub(r'"[^"]*"', "", s)
    s = re.sub(r"--[^\n]*", "", s)
    return s


def check_sql(sql, schema):
    """Return a list of problems with ``sql`` against ``schema``; empty means ok."""
    s = clean_sql(sql)
    errors = []

    # FROM/JOIN targets and their optional aliases.
    refs = {}
    used_tables = set()
    for match in re.finditer(
            r"\b(?:FROM|JOIN)\s+(\w+)(?:\s+(?:AS\s+)?(\w+))?", s, re.I):
        table, alias = match.group(1), match.group(2)
        if alias is not None and alias.upper() in SQL_KEYWORDS:
            alias = None
        if table not in schema:
            errors.append(f"unknown table {table!r}")
            continue
        used_tables.add(table)
        refs[table] = table
        if alias:
            refs[alias] = table
    if not used_tables:
        errors.append("no FROM/JOIN table referenced")
        return errors

    allowed = set()
    for table in used_tables:
        allowed |= schema[table]

    # Qualified references: alias.column must exist on the aliased table.
    qualified = rf"\b({_IDENT})\.({_IDENT})\b"
    for qualifier, column in re.findall(qualified, s):
        table = refs.get(qualifier)
        if table is None:
            errors.append(f"unknown qualifier {qualifier!r}")
        elif column not in schema[table]:
            errors.append(f"unknown column {table}.{column}")

    # Bare identifiers, excluding qualified parts, function calls, keywords,
    # table/alias names and aliases the query itself defines.
    defined_aliases = set(re.findall(r"\bAS\s+(\w+)", s, re.I))
    bare = re.sub(qualified, " ", s)
    for match in re.finditer(rf"\b({_IDENT})\b(?!\s*\()", bare):
        name = match.group(1)
        if name.upper() in SQL_KEYWORDS:
            continue
        if name in refs or name in schema:
            continue
        if name in defined_aliases or name in allowed:
            continue
        errors.append(f"unknown column {name!r}")
    return errors


def load_dashboards():
    return {p.stem: json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(DASH_DIR.glob("*.json"))}


def iter_sql(dashboard):
    """Yield ``(where, sql)`` for every panel target and template query."""
    for panel in dashboard.get("panels", []):
        for target in panel.get("targets", []):
            yield f"panel {panel.get('id')} {target.get('refId')}", target.get("rawSql", "")
    for var in dashboard.get("templating", {}).get("list", []):
        if var.get("type") == "query":
            yield f"variable {var.get('name')}", var.get("query", "")


class DashboardStructureTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.dashboards = load_dashboards()

    def test_expected_dashboard_set(self):
        self.assertEqual(set(self.dashboards), EXPECTED_DASHBOARDS)

    def test_top_level_keys(self):
        for name, dash in self.dashboards.items():
            with self.subTest(dashboard=name):
                self.assertRegex(dash.get("uid", ""), r"^xpeng-[a-z]+$")
                self.assertTrue(dash.get("title"))
                self.assertIsInstance(dash.get("schemaVersion"), int)
                self.assertGreaterEqual(dash["schemaVersion"], 36)
                self.assertIsInstance(dash.get("panels"), list)
                self.assertTrue(dash["panels"])

    def test_uid_and_title_unique(self):
        uids = [d["uid"] for d in self.dashboards.values()]
        titles = [d["title"] for d in self.dashboards.values()]
        self.assertEqual(len(set(uids)), len(uids))
        self.assertEqual(len(set(titles)), len(titles))

    def test_panels_well_formed(self):
        for name, dash in self.dashboards.items():
            ids = [p["id"] for p in dash["panels"]]
            self.assertEqual(len(set(ids)), len(ids), name)
            for panel in dash["panels"]:
                where = f"{name} panel {panel['id']}"
                with self.subTest(panel=where):
                    self.assertIn(panel.get("type"), DASHBOARD_PANEL_TYPES)
                    self.assertTrue(panel.get("title"))
                    grid = panel.get("gridPos", {})
                    for key in ("h", "w", "x", "y"):
                        self.assertIsInstance(grid.get(key), int)
                    self.assertGreaterEqual(grid["x"], 0)
                    self.assertLessEqual(grid["x"] + grid["w"], 24)
                    self.assertEqual(panel["datasource"]["uid"], DS_PLACEHOLDER)
                    self.assertTrue(panel["targets"])
                    for target in panel["targets"]:
                        self.assertIn("${vin", target["rawSql"],
                                      "every panel must be scoped to one VIN")

    def test_variable_and_datasource_placeholder(self):
        for name, dash in self.dashboards.items():
            with self.subTest(dashboard=name):
                names = [v["name"] for v in dash["templating"]["list"]]
                self.assertEqual(names, ["vin"])
                var = dash["templating"]["list"][0]
                self.assertEqual(var["type"], "query")
                self.assertEqual(var["datasource"]["uid"], DS_PLACEHOLDER)


class SchemaAgreementTests(unittest.TestCase):
    """The SQL in every dashboard must match the schema storage.py writes."""

    @classmethod
    def setUpClass(cls):
        cls.schema = parse_schema(STORAGE_PY.read_text(encoding="utf-8"))
        cls.dashboards = load_dashboards()

    def test_schema_extraction_sanity(self):
        # If the regex stops matching, every SQL check below would pass
        # vacuously against an empty schema. Pin the shape it must find.
        for table in ("vehicles", "vehicle_states", "trips", "charging_sessions",
                      "charging_samples", "energy_reports", "drive_sections",
                      "poll_log"):
            self.assertIn(table, self.schema)
        self.assertIn("battery_soc", self.schema["vehicle_states"])
        self.assertIn("energy_per_distance", self.schema["trips"])
        self.assertIn("peak_power", self.schema["charging_sessions"])
        self.assertNotIn("PRIMARY", self.schema["trips"])

    def test_every_panel_sql_matches_schema(self):
        for name, dash in self.dashboards.items():
            for where, sql in iter_sql(dash):
                with self.subTest(dashboard=name, where=where):
                    self.assertEqual(check_sql(sql, self.schema), [], sql)

    def test_each_dashboard_reads_its_topic_tables(self):
        topics = {
            "overview": {"vehicle_states", "energy_reports"},
            "drives": {"trips", "drive_sections"},
            "charges": {"charging_sessions", "charging_samples"},
            "states": {"vehicle_states", "poll_log"},
        }
        for name, expected in topics.items():
            used = set()
            for _, sql in iter_sql(self.dashboards[name]):
                used |= set(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", clean_sql(sql), re.I))
            with self.subTest(dashboard=name):
                self.assertTrue(expected <= used, f"{name} reads {sorted(used)}")


class SchemaDetectorTests(unittest.TestCase):
    """Show the SQL check can fail: a renamed storage schema must be reported."""

    @classmethod
    def setUpClass(cls):
        cls.source = STORAGE_PY.read_text(encoding="utf-8")
        cls.dashboards = load_dashboards()

    def _renamed(self, old_pattern, replacement):
        matches = re.findall(old_pattern, self.source)
        self.assertEqual(len(matches), 1, f"pattern not unique: {old_pattern}")
        return re.sub(old_pattern, replacement, self.source, count=1)

    def _errors_in(self, schema):
        found = []
        for name, dash in self.dashboards.items():
            for where, sql in iter_sql(dash):
                found += [f"{name} {where}: {e}" for e in check_sql(sql, schema)]
        return found

    def test_column_rename_is_detected(self):
        mutated = self._renamed(r"\bbattery_soc(\s+REAL)", r"soc_pct\1")
        errors = self._errors_in(parse_schema(mutated))
        self.assertTrue(any("'battery_soc'" in e for e in errors), errors)
        self.assertTrue(any(e.startswith("overview") for e in errors), errors)

    def test_bare_column_in_other_dashboard_is_detected(self):
        mutated = self._renamed(r"\benergy_per_distance(\s+REAL)", r"kwh_per_km\1")
        errors = self._errors_in(parse_schema(mutated))
        self.assertTrue(any(e.startswith("drives ") and
                            "'energy_per_distance'" in e for e in errors), errors)

    def test_table_rename_is_detected(self):
        mutated = self._renamed(r"CREATE TABLE IF NOT EXISTS energy_reports",
                                "CREATE TABLE IF NOT EXISTS energy_daily")
        errors = self._errors_in(parse_schema(mutated))
        self.assertTrue(any("unknown table 'energy_reports'" in e for e in errors), errors)

    def test_unmutated_schema_is_clean(self):
        self.assertEqual(self._errors_in(parse_schema(self.source)), [])


class CheckSqlUnitTests(unittest.TestCase):
    """Direct cases for the checker's alias and qualifier paths."""

    SCHEMA = {"trips": {"vin", "trip_id", "distance"},
              "vehicles": {"vin", "plate_no"}}

    def test_aliased_query_passes(self):
        sql = ("SELECT t.distance AS km FROM trips t "
               "JOIN vehicles v ON v.vin = t.vin WHERE v.plate_no IS NOT NULL")
        self.assertEqual(check_sql(sql, self.SCHEMA), [])

    def test_qualified_unknown_column_fails(self):
        errors = check_sql("SELECT t.nope FROM trips t", self.SCHEMA)
        self.assertEqual(errors, ["unknown column trips.nope"])

    def test_unknown_qualifier_fails(self):
        errors = check_sql("SELECT x.distance FROM trips t", self.SCHEMA)
        self.assertEqual(errors, ["unknown qualifier 'x'"])

    def test_unknown_table_fails(self):
        errors = check_sql("SELECT distance FROM nope", self.SCHEMA)
        self.assertIn("unknown table 'nope'", errors)

    def test_column_of_unreferenced_table_fails(self):
        # plate_no exists in the schema but not on the table this query reads.
        errors = check_sql("SELECT plate_no FROM trips", self.SCHEMA)
        self.assertEqual(errors, ["unknown column 'plate_no'"])

    def test_macros_literals_and_decimals_ignored(self):
        sql = ("SELECT distance AS km FROM trips WHERE vin = ${vin:sqlstring} "
               "AND trip_id >= ${__from} / 1000.0 AND vin <> 'vin_col'")
        self.assertEqual(check_sql(sql, self.SCHEMA), [])


class ProvisioningFileTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.lines = PROVISIONING_YML.read_text(encoding="utf-8").splitlines()
        cls.content = [ln for ln in cls.lines if ln.strip() and not ln.lstrip().startswith("#")]

    def test_no_tabs_and_even_indentation(self):
        for n, line in enumerate(self.lines, 1):
            self.assertNotIn("\t", line, f"tab at line {n}")
            if line.strip():
                indent = len(line) - len(line.lstrip(" "))
                self.assertEqual(indent % 2, 0, f"odd indent at line {n}")

    def test_api_version_and_top_level_keys(self):
        self.assertEqual(self.content[0], "apiVersion: 1")
        top = [ln.split(":", 1)[0] for ln in self.content if not ln.startswith(" ")]
        self.assertEqual(top, ["apiVersion", "providers"])

    def _providers(self):
        """Parse the ``providers`` list items into dicts of scalar values."""
        start = self.content.index("providers:") + 1
        items, current, options = [], None, None
        for line in self.content[start:]:
            indent = len(line) - len(line.lstrip(" "))
            body = line.strip()
            if indent == 2 and body.startswith("- "):
                current = {}
                items.append(current)
                options = None
                body = body[2:]
                indent = 4
            if current is None:
                continue
            key, _, value = body.partition(":")
            value = value.strip()
            if indent == 4 and key == "options":
                options = {}
                current["options"] = options
            elif indent == 4:
                current[key] = value
            elif indent == 6 and options is not None:
                options[key] = value
        return items

    def test_provider_required_keys(self):
        providers = self._providers()
        self.assertEqual(len(providers), 1)
        p = providers[0]
        self.assertEqual(p["name"], "xpeng-mate")
        self.assertEqual(p["type"], "file")
        self.assertEqual(p["orgId"], "1")
        self.assertIn(p["disableDeletion"], ("true", "false"))
        self.assertTrue(p["updateIntervalSeconds"].isdigit())
        self.assertIn(p["allowUiUpdates"], ("true", "false"))
        self.assertTrue(p["options"]["path"].startswith("/"))

    def test_provider_path_names_dashboard_dir(self):
        path = self._providers()[0]["options"]["path"]
        self.assertTrue(path.endswith("/xpeng-mate"), path)
        self.assertTrue(DASH_DIR.is_dir())

    def test_datasource_uid_matches_dashboards_without_placeholder(self):
        self.assertTrue(DATASOURCES_YML.is_file())
        ds_lines = [
            ln.strip() for ln in DATASOURCES_YML.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        uid_lines = [ln for ln in ds_lines if ln.startswith("uid:")]
        self.assertEqual(len(uid_lines), 1)
        ds_uid = uid_lines[0].split(":", 1)[1].strip()
        self.assertEqual(ds_uid, DS_PLACEHOLDER)
        self.assertNotIn("${", ds_uid)
        for name, dash in load_dashboards().items():
            with self.subTest(dashboard=name):
                for var in dash["templating"]["list"]:
                    self.assertEqual(var["datasource"]["uid"], ds_uid)
                    self.assertNotIn("${", var["datasource"]["uid"])
                for panel in dash["panels"]:
                    self.assertEqual(panel["datasource"]["uid"], ds_uid)
                    self.assertNotIn("${", panel["datasource"]["uid"])


if __name__ == "__main__":
    unittest.main()
