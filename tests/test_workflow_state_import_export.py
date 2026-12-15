"""Tests for the workflow_state.yml import/export contract.

Covers:
- Required manifest structure (schema, version, sections, supplemental paths)
- _validate_workflow_manifest: accepts valid manifests; rejects each violation
- _parse_workflow_manifest: parses bytes; rejects bad YAML / non-UTF-8
- _is_safe_workflow_path: pure path-safety checker
- _read_workflow_zip: extracts manifest + settings_yamls + resource_group_files;
    rejects non-ZIP, missing workflow_state.yml, unsafe paths, missing required files
- _import_workflow_bytes: dispatches correctly for .zip vs .yml filenames;
    rejects wrong extension; rejects standalone import when supplemental files are required
- ZIP export always includes workflow_state.yml with valid manifest content
- ZIP export includes region-specific folder entries (e.g.
    resource_groups_unspecified_default/<file>) when state.resource_group_files
    is non-empty
- State round-trip: selected_bas, ba_to_region, settings_yamls survive import via ZIP
"""

import html
import importlib.util
import re
import sys
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

# ---------------------------------------------------------------------------
# Shared module fixture (same pattern as test_export_zip_download.py)
# ---------------------------------------------------------------------------

SCHEMA = "powergenome-tools-workflow-state"
VERSION = 1


@pytest.fixture(scope="module")
def cluster_app():
    """Load cluster_app once per module with mocked browser globals."""
    module_names = [
        "js",
        "pyodide",
        "pyodide.ffi",
        "renewables_utils",
        "visualization_utils",
        "fast_interconnection",
        "fast_interconnection.fast_assign",
        "fast_interconnection.resource_groups",
        "cluster_app",
    ]
    original_modules = {name: sys.modules.get(name) for name in module_names}
    web_dir = None

    try:
        mock_ffi = MagicMock()
        mock_ffi.create_proxy = lambda x: x
        mock_ffi.to_js = lambda x: x
        mock_ffi.JsProxy = object

        sys.modules["js"] = MagicMock()
        sys.modules["pyodide"] = MagicMock()
        sys.modules["pyodide.ffi"] = mock_ffi

        mock_ru = MagicMock()
        mock_ru.optimize_cluster_allocation = lambda region_lcoe_data, bins, target: {
            r: 1 for r in bins
        }
        sys.modules["renewables_utils"] = mock_ru
        sys.modules["visualization_utils"] = MagicMock()
        sys.modules["fast_interconnection"] = MagicMock()
        sys.modules["fast_interconnection.fast_assign"] = MagicMock()

        mock_rg = MagicMock()
        mock_rg.DEFAULT_PROFILE_PATHS = {}
        mock_rg.build_assigned_df = MagicMock(return_value=None)
        mock_rg.build_resource_group_json = MagicMock(return_value={})
        sys.modules["fast_interconnection.resource_groups"] = mock_rg

        js = sys.modules["js"]
        js.document = MagicMock()
        js.window = MagicMock()
        js.fetch = MagicMock()
        js.Uint8Array = MagicMock()
        js.globalThis = MagicMock()
        js.L = MagicMock()

        web_dir = Path(__file__).parent.parent / "web"
        sys.path.insert(0, str(web_dir))
        module_path = web_dir / "cluster_app.py"
        spec = importlib.util.spec_from_file_location("cluster_app", module_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["cluster_app"] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        # The fixtures in this module use z134 region IDs; the app now starts on z90.
        module.state.zone_set = "z134"

        yield module
    finally:
        if web_dir is not None and str(web_dir) in sys.path:
            sys.path.remove(str(web_dir))
        for name, original in original_modules.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _minimal_manifest(
    schema=SCHEMA,
    version=VERSION,
    supplemental=None,
    forms=None,
    state=None,
    tables=None,
):
    """Return a minimal valid manifest dict."""
    return {
        "schema": schema,
        "version": version,
        "required_supplemental_files": supplemental if supplemental is not None else [],
        "forms": forms if forms is not None else {},
        "state": state if state is not None else {},
        "tables": tables if tables is not None else {},
    }


def _manifest_bytes(manifest):
    """Serialize a manifest dict to YAML bytes."""
    return yaml.safe_dump(manifest, sort_keys=False).encode("utf-8")


def _build_zip(files: dict[str, bytes | str]) -> bytes:
    """Build an in-memory ZIP from a filename->content mapping."""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            if isinstance(content, str):
                content = content.encode("utf-8")
            zf.writestr(name, content)
    return buf.getvalue()


def _capture_zip_download(ca):
    calls = []

    def _fake(filename, payload_bytes, mime_type):
        calls.append({"filename": filename, "payload_bytes": payload_bytes})

    ca._download_binary_file = _fake
    return calls


# ---------------------------------------------------------------------------
# _is_safe_workflow_path
# ---------------------------------------------------------------------------


class TestIsSafeWorkflowPath:
    @pytest.mark.parametrize(
        "path",
        [
            "workflow_state.yml",
            "settings/model_definition.yml",
            "resource_groups_unspecified_default/groups.json",
            "data/network_costs.csv",
        ],
    )
    def test_safe_paths_accepted(self, cluster_app, path):
        assert cluster_app._is_safe_workflow_path(path) is True

    @pytest.mark.parametrize(
        "path",
        [
            "",
            None,
            "/etc/passwd",
            "\\windows\\path",
            "../etc/passwd",
            "a/../b",
            "settings\\model.yml",
        ],
    )
    def test_unsafe_paths_rejected(self, cluster_app, path):
        result = cluster_app._is_safe_workflow_path(path) if path else False
        assert not result


# ---------------------------------------------------------------------------
# _validate_workflow_manifest: contract enforcement
# ---------------------------------------------------------------------------


class TestValidateWorkflowManifest:
    def test_valid_minimal_manifest_passes(self, cluster_app):
        m = _minimal_manifest()
        result = cluster_app._validate_workflow_manifest(m)
        assert result is m  # returns same dict

    def test_wrong_schema_raises(self, cluster_app):
        m = _minimal_manifest(schema="wrong-schema")
        with pytest.raises(ValueError, match="schema"):
            cluster_app._validate_workflow_manifest(m)

    def test_wrong_version_raises(self, cluster_app):
        m = _minimal_manifest(version=99)
        with pytest.raises(ValueError, match="version"):
            cluster_app._validate_workflow_manifest(m)

    def test_non_dict_raises(self, cluster_app):
        with pytest.raises(ValueError, match="mapping"):
            cluster_app._validate_workflow_manifest(["not", "a", "dict"])

    def test_missing_forms_section_raises(self, cluster_app):
        m = _minimal_manifest()
        del m["forms"]
        with pytest.raises(ValueError, match="forms"):
            cluster_app._validate_workflow_manifest(m)

    def test_missing_state_section_raises(self, cluster_app):
        m = _minimal_manifest()
        del m["state"]
        with pytest.raises(ValueError, match="state"):
            cluster_app._validate_workflow_manifest(m)

    def test_missing_tables_section_raises(self, cluster_app):
        m = _minimal_manifest()
        del m["tables"]
        with pytest.raises(ValueError, match="tables"):
            cluster_app._validate_workflow_manifest(m)

    def test_non_dict_forms_raises(self, cluster_app):
        m = _minimal_manifest(forms="not-a-dict")
        with pytest.raises(ValueError, match="forms"):
            cluster_app._validate_workflow_manifest(m)

    def test_non_dict_state_raises(self, cluster_app):
        m = _minimal_manifest(state=["list"])
        with pytest.raises(ValueError, match="state"):
            cluster_app._validate_workflow_manifest(m)

    def test_non_dict_tables_raises(self, cluster_app):
        m = _minimal_manifest(tables=42)
        with pytest.raises(ValueError, match="tables"):
            cluster_app._validate_workflow_manifest(m)

    def test_valid_supplemental_files_accepted(self, cluster_app):
        m = _minimal_manifest(
            supplemental=["resource_groups_unspecified_default/groups.json"]
        )
        result = cluster_app._validate_workflow_manifest(m)
        assert result["required_supplemental_files"] == [
            "resource_groups_unspecified_default/groups.json"
        ]

    def test_unsafe_supplemental_path_raises(self, cluster_app):
        m = _minimal_manifest(supplemental=["../evil.json"])
        with pytest.raises(ValueError, match="supplemental"):
            cluster_app._validate_workflow_manifest(m)

    def test_empty_supplemental_path_raises(self, cluster_app):
        m = _minimal_manifest(supplemental=[""])
        with pytest.raises(ValueError, match="supplemental"):
            cluster_app._validate_workflow_manifest(m)

    def test_non_list_supplemental_raises(self, cluster_app):
        m = _minimal_manifest(supplemental="not-a-list")
        with pytest.raises(ValueError, match="supplemental"):
            cluster_app._validate_workflow_manifest(m)

    def test_supplemental_with_integer_entry_raises(self, cluster_app):
        m = _minimal_manifest(supplemental=[123])
        with pytest.raises(ValueError, match="supplemental"):
            cluster_app._validate_workflow_manifest(m)


# ---------------------------------------------------------------------------
# _parse_workflow_manifest: bytes → validated manifest
# ---------------------------------------------------------------------------


class TestParseWorkflowManifest:
    def test_valid_yaml_bytes_parsed(self, cluster_app):
        m = _minimal_manifest()
        data = _manifest_bytes(m)
        result = cluster_app._parse_workflow_manifest(data)
        assert result["schema"] == SCHEMA
        assert result["version"] == VERSION

    def test_invalid_yaml_raises_value_error(self, cluster_app):
        with pytest.raises(ValueError, match="parse"):
            cluster_app._parse_workflow_manifest(b"key: [\nnot closed")

    def test_non_utf8_bytes_raises_value_error(self, cluster_app):
        with pytest.raises(ValueError, match="parse"):
            cluster_app._parse_workflow_manifest(b"\xff\xfe invalid utf-8 \x80")

    def test_yaml_list_instead_of_mapping_raises(self, cluster_app):
        data = b"- item1\n- item2\n"
        with pytest.raises(ValueError, match="mapping"):
            cluster_app._parse_workflow_manifest(data)

    def test_wrong_schema_in_bytes_raises(self, cluster_app):
        m = _minimal_manifest(schema="bad-schema")
        with pytest.raises(ValueError, match="schema"):
            cluster_app._parse_workflow_manifest(_manifest_bytes(m))


# ---------------------------------------------------------------------------
# _read_workflow_zip: ZIP parsing and validation
# ---------------------------------------------------------------------------


class TestReadWorkflowZip:
    def test_valid_minimal_zip_returns_manifest(self, cluster_app):
        m = _minimal_manifest()
        data = _build_zip({"workflow_state.yml": _manifest_bytes(m)})
        manifest, settings_yamls, resource_group_files = cluster_app._read_workflow_zip(
            data
        )
        assert manifest["schema"] == SCHEMA
        assert settings_yamls == {}
        assert resource_group_files == {}

    def test_not_a_zip_raises(self, cluster_app):
        with pytest.raises(ValueError, match="ZIP"):
            cluster_app._read_workflow_zip(b"not a zip file")

    def test_missing_workflow_state_yml_raises(self, cluster_app):
        data = _build_zip({"settings/model_definition.yml": b"x: 1\n"})
        with pytest.raises(ValueError, match="workflow_state.yml"):
            cluster_app._read_workflow_zip(data)

    def test_unsafe_path_in_zip_raises(self, cluster_app):
        m = _minimal_manifest()
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                "../evil.txt": b"evil",
            }
        )
        with pytest.raises(ValueError, match="unsafe"):
            cluster_app._read_workflow_zip(data)

    def test_missing_required_supplemental_file_raises(self, cluster_app):
        m = _minimal_manifest(
            supplemental=["resource_groups_unspecified_default/groups.json"]
        )
        data = _build_zip({"workflow_state.yml": _manifest_bytes(m)})
        with pytest.raises(ValueError, match="missing"):
            cluster_app._read_workflow_zip(data)

    def test_settings_yamls_extracted_from_settings_folder(self, cluster_app):
        m = _minimal_manifest()
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                "settings/model_definition.yml": b"regions: []\n",
                "settings/fuels.yml": b"fuels: {}\n",
            }
        )
        _, settings_yamls, _ = cluster_app._read_workflow_zip(data)
        assert "model_definition.yml" in settings_yamls
        assert settings_yamls["model_definition.yml"] == "regions: []\n"
        assert "fuels.yml" in settings_yamls

    def test_resource_group_files_extracted_when_required(self, cluster_app):
        """Required supplemental paths are parsed generically: any path that is
        not settings/ or extra_inputs/ is a resource-group file, keyed by the
        basename after the first '/'."""
        folder = cluster_app._get_resource_group_name()
        groups_content = b'{"groups": []}'
        m = _minimal_manifest(supplemental=[f"{folder}/groups.json"])
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                f"{folder}/groups.json": groups_content,
            }
        )
        _, _, resource_group_files = cluster_app._read_workflow_zip(data)
        assert "groups.json" in resource_group_files
        assert resource_group_files["groups.json"] == groups_content

    def test_resource_group_files_roundtrip_region_specific_folder(self, cluster_app):
        """A ZIP whose manifest references a region-specific resource-group folder
        (e.g. resource_groups_2r_Eastern-Western_nercr/<file>) parses back into
        plain basename keys — an export/import round trip."""
        folder = "resource_groups_2r_Eastern-Western_nercr"
        m = _minimal_manifest(
            supplemental=[
                f"{folder}/solar_lcoe_x.parquet",
                f"{folder}/wind_lcoe_y.parquet",
            ]
        )
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                f"{folder}/solar_lcoe_x.parquet": b"solar",
                f"{folder}/wind_lcoe_y.parquet": b"wind",
            }
        )
        _, _, resource_group_files = cluster_app._read_workflow_zip(data)
        assert resource_group_files == {
            "solar_lcoe_x.parquet": b"solar",
            "wind_lcoe_y.parquet": b"wind",
        }

    def test_resource_group_file_without_folder_prefix_not_required(self, cluster_app):
        """A required file path with no '/' is still read as a resource-group file."""
        m = _minimal_manifest(supplemental=["groups.json"])
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                "groups.json": b"{}",
            }
        )
        _, _, resource_group_files = cluster_app._read_workflow_zip(data)
        assert resource_group_files == {"groups.json": b"{}"}

    def test_non_required_resource_group_files_not_extracted(self, cluster_app):
        """Files in the resource-group folder that are NOT in
        required_supplemental_files are not extracted (only required files are
        returned)."""
        m = _minimal_manifest(supplemental=[])  # nothing required
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                "resource_groups_unspecified_default/extra.json": b"{}",
            }
        )
        _, _, resource_group_files = cluster_app._read_workflow_zip(data)
        assert resource_group_files == {}

    def test_settings_yaml_extension_is_also_accepted(self, cluster_app):
        m = _minimal_manifest()
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                "settings/config.yaml": b"key: value\n",
            }
        )
        _, settings_yamls, _ = cluster_app._read_workflow_zip(data)
        assert "config.yaml" in settings_yamls


# ---------------------------------------------------------------------------
# _import_workflow_bytes: dispatch logic
# ---------------------------------------------------------------------------


class TestImportWorkflowBytes:
    async def test_wrong_filename_extension_raises(self, cluster_app):
        with pytest.raises(ValueError, match="workflow_state.yml"):
            await cluster_app._import_workflow_bytes(b"data", "some_file.csv")

    async def test_txt_extension_raises(self, cluster_app):
        with pytest.raises(ValueError, match="workflow_state.yml"):
            await cluster_app._import_workflow_bytes(b"data", "workflow_state.txt")

    async def test_standalone_yml_with_required_files_raises(self, cluster_app):
        """A standalone .yml with required supplemental files must reject and
        prompt the user to upload the full ZIP instead."""
        m = _minimal_manifest(
            supplemental=["resource_groups_unspecified_default/groups.json"]
        )
        with pytest.raises(ValueError, match="supplemental"):
            await cluster_app._import_workflow_bytes(
                _manifest_bytes(m), "workflow_state.yml"
            )

    async def test_standalone_yml_no_supplemental_files_restores_state(
        self, cluster_app
    ):
        """A standalone workflow_state.yml with no required supplemental files
        should succeed and restore state fields without error."""
        m = _minimal_manifest(
            state={"selected_bas": ["BA1", "BA2"], "is_clustered": True},
        )
        # Should not raise; DOM calls are safe with MagicMock
        await cluster_app._import_workflow_bytes(
            _manifest_bytes(m), "workflow_state.yml"
        )
        assert "BA1" in cluster_app.state.selected_bas
        assert "BA2" in cluster_app.state.selected_bas
        assert cluster_app.state.is_clustered is True

    async def test_standalone_yaml_extension_accepted(self, cluster_app):
        """workflow_state.yaml (with 'a') is also accepted for standalone import."""
        m = _minimal_manifest(state={"is_manual_mode": False})
        await cluster_app._import_workflow_bytes(
            _manifest_bytes(m), "workflow_state.yaml"
        )

    async def test_z90_import_switches_inputs_before_restoring(
        self, cluster_app, monkeypatch
    ):
        monkeypatch.setattr(cluster_app, "state", cluster_app.AppState())

        async def activate_zone(_select, zone_set):
            cluster_app.state.zone_set = zone_set

        monkeypatch.setattr(cluster_app, "switch_zone_set", activate_zone)
        manifest = _minimal_manifest(
            state={"zone_set": "z90", "selected_bas": ["WA_W"]}
        )
        await cluster_app._import_workflow_bytes(
            _manifest_bytes(manifest), "workflow_state.yml"
        )

        assert cluster_app.state.zone_set == "z90"
        assert cluster_app.state.selected_bas == {"WA_W"}
        assert cluster_app.build_workflow_state_manifest()["state"]["zone_set"] == "z90"

    async def test_zip_import_restores_settings_yamls(self, cluster_app):
        """ZIP import overwrites state.settings_yamls with files from settings/."""
        m = _minimal_manifest()
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                "settings/model_definition.yml": b"regions:\n  - R1\n",
            }
        )
        await cluster_app._import_workflow_bytes(data, "export.zip")
        assert "model_definition.yml" in cluster_app.state.settings_yamls
        assert "R1" in cluster_app.state.settings_yamls["model_definition.yml"]

    async def test_zip_import_restores_resource_group_files(self, cluster_app):
        """ZIP import populates state.resource_group_files for required entries."""
        folder = cluster_app._get_resource_group_name()
        grp = b'{"resource_groups": []}'
        m = _minimal_manifest(supplemental=[f"{folder}/groups.json"])
        data = _build_zip(
            {
                "workflow_state.yml": _manifest_bytes(m),
                f"{folder}/groups.json": grp,
            }
        )
        await cluster_app._import_workflow_bytes(data, "export.zip")
        assert cluster_app.state.resource_group_files.get("groups.json") == grp


# ---------------------------------------------------------------------------
# ZIP export always writes workflow_state.yml at the archive root
# ---------------------------------------------------------------------------


class TestZipExportIncludesWorkflowState:
    def test_workflow_state_yml_present_in_export(self, cluster_app):
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            assert "workflow_state.yml" in zf.namelist()

    def test_workflow_state_yml_is_valid_manifest(self, cluster_app):
        """The embedded workflow_state.yml round-trips as a valid manifest."""
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            raw = zf.read("workflow_state.yml")
        manifest = yaml.safe_load(raw)
        assert manifest["schema"] == SCHEMA
        assert manifest["version"] == VERSION
        for section in ("forms", "state", "tables"):
            assert isinstance(manifest[section], dict), f"'{section}' must be a dict"

    def test_resource_groups_included_in_zip_when_state_populated(self, cluster_app):
        """Region-specific folder entries appear in the ZIP when state.resource_group_files is set."""
        folder = cluster_app._get_resource_group_name()
        grp_bytes = b'{"resource_groups": []}'
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {"groups.json": grp_bytes}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            names = zf.namelist()
            assert f"{folder}/groups.json" in names
            assert zf.read(f"{folder}/groups.json") == grp_bytes

    def test_resource_groups_listed_in_manifest_supplemental(self, cluster_app):
        """resource_group_files filenames appear in required_supplemental_files under
        the region-specific folder."""
        folder = cluster_app._get_resource_group_name()
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {"assignments.csv": b"a,b\n1,2\n"}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            manifest = yaml.safe_load(zf.read("workflow_state.yml"))
        assert f"{folder}/assignments.csv" in manifest["required_supplemental_files"]

    def test_resource_group_with_unsafe_filename_excluded_from_zip(self, cluster_app):
        """Files with path-traversal names in resource_group_files are silently skipped."""
        folder = cluster_app._get_resource_group_name()
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {
            "safe.json": b"{}",
            "../evil.sh": b"rm -rf /",
        }
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            names = set(zf.namelist())
        assert f"{folder}/safe.json" in names
        assert f"{folder}/../evil.sh" not in names
        assert "../evil.sh" not in names


# ---------------------------------------------------------------------------
# State round-trip: export ZIP → _read_workflow_zip → _restore_workflow_state
# ---------------------------------------------------------------------------


class TestStateRoundTrip:
    # CLUSTER_COLORS is imported from mocked visualization_utils so len() == 0,
    # causing a ZeroDivisionError in update_map_cluster_colors when region_aggregations
    # is truthy.  Patch it on the module directly in tests that need it.
    # NOTE: This is a testability defect — CLUSTER_COLORS should be guarded or
    # injectable; reported without editing application code.
    _COLORS = ["#111111", "#222222", "#333333", "#444444"]

    def test_selected_bas_and_ba_to_region_survive_roundtrip(self, cluster_app):
        """selected_bas and ba_to_region written into state are recovered after import."""
        cluster_app.CLUSTER_COLORS = self._COLORS  # prevent ZeroDivisionError
        cluster_app.state.selected_bas = {"BA1", "BA2", "BA3"}
        cluster_app.state.ba_to_region = {
            "BA1": "Region1",
            "BA2": "Region1",
            "BA3": "Region2",
        }
        cluster_app.state.current_grouping = "test_group"
        cluster_app.state.is_clustered = True
        cluster_app.state.is_manual_mode = False
        cluster_app.state.region_aggregations = {
            "Region1": ["BA1", "BA2"],
            "Region2": ["BA3"],
        }
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        # Reset state before import
        cluster_app.state.selected_bas = set()
        cluster_app.state.ba_to_region = {}
        cluster_app.state.is_clustered = False

        # Import from the exported ZIP bytes
        zip_bytes = calls[0]["payload_bytes"]
        manifest, settings_yamls, resource_group_files = cluster_app._read_workflow_zip(
            zip_bytes
        )
        cluster_app._restore_workflow_state(
            manifest, settings_yamls, resource_group_files
        )

        assert cluster_app.state.selected_bas == {"BA1", "BA2", "BA3"}
        assert cluster_app.state.ba_to_region == {
            "BA1": "Region1",
            "BA2": "Region1",
            "BA3": "Region2",
        }
        assert cluster_app.state.is_clustered is True

    def test_settings_yamls_content_survives_roundtrip(self, cluster_app):
        """settings_yamls content in the ZIP overrides any manifest-embedded version."""
        cluster_app.CLUSTER_COLORS = self._COLORS
        yaml_content = "regions:\n  - RegionA\n  - RegionB\n"
        cluster_app.state.settings_yamls = {"model_definition.yml": yaml_content}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.region_aggregations = None  # avoid update_map_cluster_colors
        cluster_app.state.resource_group_files = {}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        cluster_app.state.settings_yamls = {}

        zip_bytes = calls[0]["payload_bytes"]
        manifest, settings_yamls, resource_group_files = cluster_app._read_workflow_zip(
            zip_bytes
        )
        cluster_app._restore_workflow_state(
            manifest, settings_yamls, resource_group_files
        )

        assert "model_definition.yml" in cluster_app.state.settings_yamls
        assert "RegionA" in cluster_app.state.settings_yamls["model_definition.yml"]

    def test_resource_group_files_survive_roundtrip(self, cluster_app):
        """resource_group_files bytes survive an export/import ZIP round-trip."""
        cluster_app.CLUSTER_COLORS = self._COLORS
        grp_bytes = b'{"resource_groups": [{"id": "rg1"}]}'
        cluster_app.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.region_aggregations = None  # avoid update_map_cluster_colors
        cluster_app.state.resource_group_files = {"groups.json": grp_bytes}
        calls = _capture_zip_download(cluster_app)

        cluster_app.on_download_all_settings(None)

        cluster_app.state.resource_group_files = {}

        zip_bytes = calls[0]["payload_bytes"]
        manifest, settings_yamls, resource_group_files = cluster_app._read_workflow_zip(
            zip_bytes
        )
        cluster_app._restore_workflow_state(
            manifest, settings_yamls, resource_group_files
        )

        assert cluster_app.state.resource_group_files.get("groups.json") == grp_bytes


# ---------------------------------------------------------------------------
# Manifest omits derived renewables_curve_data
# ---------------------------------------------------------------------------


class TestManifestOmitsDerivedRenewablesCurveData:
    """Verify that build_workflow_state_manifest never serialises
    renewables_curve_data (a runtime-derived cache) into the manifest.

    The contract is:
      * manifest["state"] must NOT contain a 'renewables_curve_data' key.
      * manifest["tables"] must NOT contain a 'renewables_curve_data' key.

    This is intentional: the curve data is large and is always recomputed from
    the uploaded LCOE tables / resource-group assignments after import.
    """

    def _setup_state_with_curve_data(self, ca):
        """Populate state with pre-computed renewables_curve_data so that if the
        manifest builder accidentally serialises it the tests will catch it."""
        ca.state.renewables_curve_data = {
            "landbasedwind": {
                "RegionA": {
                    "cum_capacity": [0.0, 100.0, 200.0],
                    "lcoe": [30.0, 35.0, 42.0],
                    "lcoe_max": 42.0,
                }
            },
            "utilitypv": {
                "RegionB": {
                    "cum_capacity": [0.0, 50.0],
                    "lcoe": [25.0, 28.0],
                    "lcoe_max": 28.0,
                }
            },
        }
        ca.state.settings_yamls = {"model_definition.yml": "x: 1\n"}
        ca.state.emission_policies_df = None
        ca.state.resource_group_files = {}

    def test_build_manifest_state_has_no_renewables_curve_data(self, cluster_app):
        """build_workflow_state_manifest must not include renewables_curve_data
        in the 'state' section even when state holds populated curve data."""
        self._setup_state_with_curve_data(cluster_app)
        manifest = cluster_app.build_workflow_state_manifest()
        assert "renewables_curve_data" not in manifest["state"], (
            "manifest['state'] must not contain 'renewables_curve_data'; "
            "curve data is always recalculated on import."
        )

    def test_build_manifest_tables_has_no_renewables_curve_data(self, cluster_app):
        """build_workflow_state_manifest must not include renewables_curve_data
        in the 'tables' section even when state holds populated curve data."""
        self._setup_state_with_curve_data(cluster_app)
        manifest = cluster_app.build_workflow_state_manifest()
        assert (
            "renewables_curve_data" not in manifest["tables"]
        ), "manifest['tables'] must not contain 'renewables_curve_data'."

    def test_exported_zip_manifest_state_has_no_renewables_curve_data(
        self, cluster_app
    ):
        """The workflow_state.yml embedded in the exported ZIP must not carry
        renewables_curve_data in its 'state' mapping."""
        self._setup_state_with_curve_data(cluster_app)
        calls = _capture_zip_download(cluster_app)
        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            manifest = yaml.safe_load(zf.read("workflow_state.yml"))

        assert (
            "renewables_curve_data" not in manifest["state"]
        ), "Exported ZIP manifest must omit renewables_curve_data from 'state'."

    def test_exported_zip_manifest_tables_has_no_renewables_curve_data(
        self, cluster_app
    ):
        """The workflow_state.yml embedded in the exported ZIP must not carry
        renewables_curve_data in its 'tables' mapping."""
        self._setup_state_with_curve_data(cluster_app)
        calls = _capture_zip_download(cluster_app)
        cluster_app.on_download_all_settings(None)

        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            manifest = yaml.safe_load(zf.read("workflow_state.yml"))

        assert (
            "renewables_curve_data" not in manifest["tables"]
        ), "Exported ZIP manifest must omit renewables_curve_data from 'tables'."

    def test_uploaded_lcoe_onshorewind_is_persisted_in_tables(self, cluster_app):
        """Uploaded LCOE data (the source from which curves are derived) IS
        serialised under tables so it survives the round-trip."""
        import pandas as pd

        self._setup_state_with_curve_data(cluster_app)
        cluster_app.state.uploaded_lcoe_onshorewind = pd.DataFrame(
            {
                "region": ["RegionA", "RegionA"],
                "cpa_mw": [100.0, 150.0],
                "cf": [0.35, 0.38],
                "lcoe": [30.0, 35.0],
            }
        )
        manifest = cluster_app.build_workflow_state_manifest()
        tables = manifest["tables"]
        assert (
            "uploaded_lcoe_onshorewind" in tables
        ), "uploaded_lcoe_onshorewind source table must appear in manifest tables."
        assert tables["uploaded_lcoe_onshorewind"] is not None
        cluster_app.state.uploaded_lcoe_onshorewind = None  # clean up

    def test_resource_group_assignments_is_persisted_in_tables(self, cluster_app):
        """resource_group_assignments (the other LCOE source) IS serialised
        under tables so that curves can be recomputed on import."""
        import pandas as pd

        self._setup_state_with_curve_data(cluster_app)
        cluster_app.state.resource_group_assignments = pd.DataFrame(
            {
                "tech": ["landbasedwind"],
                "model_region": ["RegionA"],
                "cpa_mw": [100.0],
                "cf": [0.35],
                "lcoe": [30.0],
            }
        )
        manifest = cluster_app.build_workflow_state_manifest()
        tables = manifest["tables"]
        assert (
            "resource_group_assignments" in tables
        ), "resource_group_assignments source table must appear in manifest tables."
        assert tables["resource_group_assignments"] is not None
        cluster_app.state.resource_group_assignments = None  # clean up

    def test_resource_group_lcoe_sources_are_not_duplicated_in_manifest(
        self, cluster_app
    ):
        """Generated LCOE Parquet files are the source of truth in a ZIP."""
        import pandas as pd

        self._setup_state_with_curve_data(cluster_app)
        cluster_app.state.resource_group_files = {
            "onshorewind_lcoe_RegionA.parquet": b"parquet",
            "solar_lcoe_RegionA.parquet": b"parquet",
        }
        cluster_app.state.resource_group_assignments = pd.DataFrame(
            {"tech": ["onshorewind"], "model_region": ["RegionA"]}
        )
        cluster_app.state.uploaded_lcoe_onshorewind = pd.DataFrame(
            {"region": ["RegionA"], "cpa_mw": [1], "cf": [0.3], "lcoe": [20]}
        )
        cluster_app.state.uploaded_lcoe_solar = pd.DataFrame(
            {"region": ["RegionA"], "cpa_mw": [1], "cf": [0.2], "lcoe": [25]}
        )

        tables = cluster_app.build_workflow_state_manifest()["tables"]

        assert "resource_group_assignments" not in tables
        assert "uploaded_lcoe_onshorewind" not in tables
        assert "uploaded_lcoe_solar" not in tables


# ---------------------------------------------------------------------------
# Import resets renewables_curve_data and triggers recompute
# ---------------------------------------------------------------------------


class TestImportResetsAndRecomputesCurveData:
    """After _restore_workflow_state the runtime cache renewables_curve_data
    must be cleared to {}, and the async recompute must be scheduled whenever
    the source data (resource_group_assignments) is available.

    We do not test the async coroutine itself because asyncio.create_task
    requires a running event loop; instead we verify:
      1. renewables_curve_data is reset to {} immediately after restore.
      2. uploaded LCOE DataFrames are attached to state so the recompute
         path has the data it needs.
    """

    _COLORS = ["#111111", "#222222", "#333333", "#444444"]

    def _make_manifest_with_lcoe_table(self, ca):
        """Return a minimal manifest that carries an uploaded_lcoe_onshorewind
        table payload, simulating a workflow that had LCOE data before export."""
        import pandas as pd

        df = pd.DataFrame(
            {
                "region": ["RegionA", "RegionA"],
                "cpa_mw": [100.0, 200.0],
                "cf": [0.30, 0.35],
                "lcoe": [30.0, 36.0],
            }
        )
        # Use the app's own helper to produce the payload dict
        payload = ca._workflow_dataframe_payload(df)
        return _minimal_manifest(
            tables={
                "uploaded_lcoe_onshorewind": payload,
                "uploaded_lcoe_solar": None,
                "emission_policies": None,
                "network_costs": None,
                "resource_group_assignments": None,
            }
        )

    def test_restore_clears_renewables_curve_data(self, cluster_app):
        """renewables_curve_data must be reset to {} when a workflow is restored,
        regardless of what was in state before the import."""
        cluster_app.CLUSTER_COLORS = self._COLORS
        # Pre-populate curve data to simulate a session that had already computed curves
        cluster_app.state.renewables_curve_data = {
            "landbasedwind": {"OldRegion": {"cum_capacity": [0, 100], "lcoe": [30, 40]}}
        }
        m = _minimal_manifest()
        cluster_app._restore_workflow_state(m)
        assert cluster_app.state.renewables_curve_data == {}, (
            "renewables_curve_data must be cleared to {} on restore so the "
            "recompute path runs clean."
        )

    async def test_restore_from_zip_clears_renewables_curve_data(self, cluster_app):
        """ZIP import must also reset renewables_curve_data to {}."""
        cluster_app.CLUSTER_COLORS = self._COLORS
        cluster_app.state.renewables_curve_data = {"utilitypv": {"R": {}}}
        m = _minimal_manifest()
        data = _build_zip({"workflow_state.yml": _manifest_bytes(m)})
        await cluster_app._import_workflow_bytes(data, "export.zip")
        assert cluster_app.state.renewables_curve_data == {}

    def test_restore_attaches_uploaded_lcoe_onshorewind_for_recompute(
        self, cluster_app
    ):
        """After restoring a manifest that carries uploaded_lcoe_onshorewind,
        state.uploaded_lcoe_onshorewind must be a non-None DataFrame so the
        subsequent async recompute has access to the LCOE source data."""
        cluster_app.CLUSTER_COLORS = self._COLORS
        m = self._make_manifest_with_lcoe_table(cluster_app)
        cluster_app._restore_workflow_state(m)
        result = cluster_app.state.uploaded_lcoe_onshorewind
        assert result is not None, (
            "uploaded_lcoe_onshorewind must be restored from manifest tables "
            "so that _compute_renewables_clusters can recompute curve data."
        )
        assert list(result.columns) == ["region", "cpa_mw", "cf", "lcoe"] or set(
            result.columns
        ) >= {
            "region",
            "cpa_mw",
            "cf",
            "lcoe",
        }, "Restored LCOE DataFrame must include 'region', 'cpa_mw', 'cf', 'lcoe' columns."

    def test_restore_attaches_resource_group_assignments_for_recompute(
        self, cluster_app
    ):
        """If the manifest tables carry resource_group_assignments, the restored
        state must make it available for the async recompute."""
        import pandas as pd

        cluster_app.CLUSTER_COLORS = self._COLORS
        df = pd.DataFrame(
            {
                "tech": ["landbasedwind", "landbasedwind"],
                "model_region": ["RegionA", "RegionA"],
                "cpa_mw": [80.0, 120.0],
                "cf": [0.32, 0.36],
                "lcoe": [28.0, 33.0],
            }
        )
        payload = cluster_app._workflow_dataframe_payload(df)
        m = _minimal_manifest(
            tables={
                "resource_group_assignments": payload,
                "uploaded_lcoe_onshorewind": None,
                "uploaded_lcoe_solar": None,
                "emission_policies": None,
                "network_costs": None,
            }
        )
        cluster_app._restore_workflow_state(m)
        result = cluster_app.state.resource_group_assignments
        assert result is not None, (
            "resource_group_assignments must be restored from manifest tables "
            "so that _compute_renewables_clusters can recompute curve data."
        )
        assert {"tech", "model_region", "lcoe"} <= set(
            result.columns
        ), "Restored resource_group_assignments must include tech, model_region, lcoe."

    def test_resource_group_parquet_rebuilds_lcoe_source_table(self, cluster_app):
        """ZIP LCOE Parquet data is normalized for renewables recomputation."""
        import pandas as pd

        source = pd.DataFrame(
            {
                "model_region": ["RegionA"],
                "capacity_mw": [100.0],
                "cf": [0.35],
                "lcoe": [30.0],
            }
        )
        cluster_app.pd.read_parquet = lambda _: source.copy()

        restored = cluster_app._load_resource_group_lcoe_tables(
            {"onshorewind_lcoe_RegionA.parquet": b"ignored"}
        )

        assert list(restored["onshorewind"].columns) == [
            "tech",
            "model_region",
            "cpa_mw",
            "cf",
            "lcoe",
        ]
        assert restored["onshorewind"].iloc[0]["tech"] == "onshorewind"

    def test_rebuilt_assignments_feed_lcoe_loader(self, cluster_app):
        """The reconstructed assignments table must satisfy the column contract
        that _load_resource_group_lcoe_df enforces (tech/model_region/...)."""
        import pandas as pd

        source = pd.DataFrame(
            {
                "model_region": ["RegionA"],
                "capacity_mw": [100.0],
                "cf": [0.35],
                "lcoe": [30.0],
            }
        )
        cluster_app.pd.read_parquet = lambda _: source.copy()
        restored = cluster_app._load_resource_group_lcoe_tables(
            {"onshorewind_lcoe_RegionA.parquet": b"ignored"}
        )
        cluster_app.state.resource_group_assignments = pd.concat(
            list(restored.values()), ignore_index=True
        )

        df = cluster_app._load_resource_group_lcoe_df("onshorewind")

        assert df is not None
        assert list(df.columns) == ["region", "capacity_mw", "cf", "lcoe"]
        assert df.iloc[0]["region"] == "RegionA"

    def test_manifest_state_section_does_not_carry_stale_curve_data_after_roundtrip(
        self, cluster_app
    ):
        """Full export → parse manifest → re-examine: stale curves must not
        appear in the manifest's 'state' section even after state held them."""
        import pandas as pd

        cluster_app.CLUSTER_COLORS = self._COLORS
        cluster_app.state.renewables_curve_data = {
            "landbasedwind": {"RegionX": {"cum_capacity": [0], "lcoe": [50]}}
        }
        cluster_app.state.settings_yamls = {"m.yml": "x: 1\n"}
        cluster_app.state.emission_policies_df = None
        cluster_app.state.resource_group_files = {}
        cluster_app.state.uploaded_lcoe_onshorewind = pd.DataFrame(
            {"region": ["RegionX"], "cpa_mw": [100.0], "cf": [0.3], "lcoe": [50.0]}
        )
        calls = _capture_zip_download(cluster_app)
        cluster_app.on_download_all_settings(None)
        cluster_app.state.uploaded_lcoe_onshorewind = None

        # Parse the exported manifest
        buf = BytesIO(calls[0]["payload_bytes"])
        with zipfile.ZipFile(buf) as zf:
            manifest = yaml.safe_load(zf.read("workflow_state.yml"))

        # Restore from the parsed manifest into a clean state
        cluster_app.state.renewables_curve_data = {}
        cluster_app._restore_workflow_state(manifest)

        # Curve data must not come back through the manifest; only {} is valid here
        assert cluster_app.state.renewables_curve_data == {}, (
            "After round-trip import the curve data must be {} because the manifest "
            "omits it; the recompute path fills it later asynchronously."
        )


# ---------------------------------------------------------------------------
# Step 3 (Existing Plants) clustering output
# ---------------------------------------------------------------------------


_PLANT_CC_TECH = "Natural Gas Fired Combined Cycle"


@pytest.fixture
def plant_env(cluster_app, monkeypatch):
    """Run real plant clustering with isolated app state and browser stubs."""
    import pandas as pd

    ca = cluster_app
    monkeypatch.setattr(ca, "state", ca.AppState())
    monkeypatch.setattr(
        ca, "CLUSTER_COLORS", ["#111111", "#222222", "#333333", "#444444"]
    )

    # 3 plants in ba1, 2 in ba2; all one technology unless a test varies them.
    ca.state.selected_bas = {"ba1", "ba2"}
    ca.state.plants_df = pd.DataFrame(
        {
            "plant_id": [1, 2, 3, 4, 5],
            "technology": [_PLANT_CC_TECH] * 5,
            "capacity_mw": [500.0, 600.0, 550.0, 400.0, 450.0],
            "heat_rate_mmbtu_mwh": [6.0, 9.0, 7.0, 6.5, 8.5],
            "fom_per_mwyr": [20.0, 25.0, 22.0, 18.0, 21.0],
        }
    )
    ca.state.plant_region_map = pd.DataFrame(
        {
            "plant_id": [1, 2, 3, 4, 5],
            "region": ["ba1", "ba1", "ba1", "ba2", "ba2"],
        }
    )

    elements = {}

    def _get_element(element_id):
        el = elements.get(element_id)
        if el is None:
            el = MagicMock()
            elements[element_id] = el
        return el

    _get_element("plantBudget").value = "10"
    _get_element("capThreshold").value = "0"
    _get_element("hrThreshold").value = "0.5"
    _get_element("groupTechDefault").checked = True
    _get_element("plantYamlOut").value = ""
    for element_id in ("omitAvailableList", "omitSelectedList"):
        el = _get_element(element_id)
        el.options = []
        el.selectedOptions = []
    monkeypatch.setattr(ca.document, "getElementById", _get_element)

    return ca, elements


class TestRestorePlantClusteringOutputs:
    """Importing a workflow that carries plant_cluster_settings must rebuild
    the Step 3 (Existing Plants) outputs (plant_groups, plant_candidates, the
    plantYamlOut textarea) by re-running on_run_plant_clustering, and must
    re-apply the imported plant_candidate_overrides.

    Failure contract: if the re-run raises or produces no groups, the imported
    plant_cluster_settings / plant_candidate_overrides are kept unchanged so
    export still uses them.
    """

    _TECH = _PLANT_CC_TECH

    def _manifest(self, settings=None, overrides=None, include_settings=True):
        state = {
            "selected_bas": ["ba1", "ba2"],
            "ba_to_region": {"ba1": "RegA", "ba2": "RegB"},
            "is_clustered": True,
            "region_aggregations": {"RegA": ["ba1"], "RegB": ["ba2"]},
            "plant_candidate_overrides": overrides or [],
        }
        if include_settings:
            state["plant_cluster_settings"] = (
                settings
                if settings is not None
                else {
                    "num_clusters": {self._TECH: 2},
                    "group_technologies": True,
                    "tech_groups": {},
                    "alt_num_clusters": {},
                }
            )
        return _minimal_manifest(state=state)

    def test_import_with_plant_cluster_settings_triggers_rebuild(self, plant_env):
        """The on_run_plant_clustering path runs on import and the Step 3
        outputs (plant_groups + YAML textarea) are populated."""
        ca, elements = plant_env
        m = self._manifest()

        ca._restore_workflow_state(m)

        assert (
            ca.state.plant_groups
        ), "plant_groups must be rebuilt by the re-run during restore"
        assert {g["model_region"] for g in ca.state.plant_groups} == {
            "RegA",
            "RegB",
        }
        assert ca.state.plant_cluster_settings is not None
        yaml_out = elements["plantYamlOut"].value
        assert (
            isinstance(yaml_out, str) and "num_clusters" in yaml_out
        ), "plantYamlOut textarea must contain the rebuilt clustering YAML"
        result_text = elements["plantResultText"].textContent
        assert "Plant clustering ready" in result_text

    def test_imported_overrides_reapplied_and_stale_overrides_dropped(self, plant_env):
        """Overrides matching a rebuilt group are kept and reflected in the
        regenerated YAML; overrides with no matching group are dropped."""
        ca, elements = plant_env
        overrides = [
            # Valid: RegB rebuilt with 2 clusters by default; overriding to 3
            # lifts the tech default to 3 in the regenerated YAML.
            {
                "model_region": "RegB",
                "tech_group": self._TECH,
                "num_clusters": 3,
            },
            # Stale: no rebuilt group matches this key.
            {
                "model_region": "NoRegion",
                "tech_group": "NoTech",
                "num_clusters": 5,
            },
        ]
        m = self._manifest(overrides=overrides)

        ca._restore_workflow_state(m)

        assert ca.state.plant_candidate_overrides == {
            ("RegB", self._TECH): 3
        }, "Only overrides matching a rebuilt group must survive the restore"
        yaml_out = elements["plantYamlOut"].value
        assert f"{self._TECH}: 3" in yaml_out, (
            "Regenerated YAML must reflect the re-applied override "
            "(tech default lifted to 3 clusters)"
        )

    def test_rerun_exception_preserves_imported_settings(self, plant_env, monkeypatch):
        """If on_run_plant_clustering raises, the imported settings and
        overrides are restored unchanged."""
        ca, _ = plant_env
        settings = {"num_clusters": {self._TECH: 4}, "group_technologies": True}
        overrides = [
            {"model_region": "RegA", "tech_group": self._TECH, "num_clusters": 2}
        ]
        monkeypatch.setattr(
            ca,
            "on_run_plant_clustering",
            MagicMock(side_effect=RuntimeError("boom")),
        )

        ca._restore_workflow_state(self._manifest(settings, overrides))

        assert ca.state.plant_cluster_settings == settings
        assert ca.state.plant_candidate_overrides == {("RegA", self._TECH): 2}
        assert ca.state.plant_groups == []

    def test_rerun_with_no_groups_preserves_imported_settings(
        self, plant_env, monkeypatch
    ):
        """If the re-run returns without populating plant_groups, the imported
        settings and overrides are preserved unchanged."""
        ca, _ = plant_env
        settings = {"num_clusters": {self._TECH: 4}, "group_technologies": True}
        overrides = [
            {"model_region": "RegA", "tech_group": self._TECH, "num_clusters": 2}
        ]
        monkeypatch.setattr(ca, "on_run_plant_clustering", MagicMock())
        # The mocked run must not populate groups itself.
        ca.state.plant_groups = []

        ca._restore_workflow_state(self._manifest(settings, overrides))

        assert ca.state.plant_cluster_settings == settings
        assert ca.state.plant_candidate_overrides == {("RegA", self._TECH): 2}

    def test_no_plant_cluster_settings_in_manifest_is_noop(
        self, plant_env, monkeypatch
    ):
        """A manifest without plant_cluster_settings must not trigger a
        clustering re-run (early return, no error)."""
        ca, _ = plant_env
        runner = MagicMock()
        monkeypatch.setattr(ca, "on_run_plant_clustering", runner)
        ca.state.plant_groups = []
        m = self._manifest(include_settings=False)

        ca._restore_workflow_state(m)

        runner.assert_not_called()
        assert ca.state.plant_cluster_settings is None
        assert ca.state.plant_groups == []


class TestLivePlantClusteringOutputs:
    def test_clear_groups_waits_for_first_run_then_refreshes_ungrouped_yaml(
        self, plant_env
    ):
        ca, elements = plant_env
        standalone_tech = "Petroleum Liquids"
        ca.state.plants_df.loc[0, "technology"] = standalone_tech
        ca.on_reset_groups(None)

        ca.on_clear_groups(None)

        assert elements["plantYamlOut"].value == ""
        assert ca.state.plant_cluster_settings is None
        assert ca.state.plant_groups == []

        ca.on_reset_groups(None)
        ca.on_run_plant_clustering(None)
        grouped = yaml.safe_load(elements["plantYamlOut"].value)
        assert grouped["group_technologies"] is True
        assert standalone_tech in grouped["tech_groups"]["Other_peaker"]
        assert set(grouped["num_clusters"]) == {_PLANT_CC_TECH, "Other_peaker"}

        ca.on_clear_groups(None)

        ungrouped = yaml.safe_load(elements["plantYamlOut"].value)
        assert ungrouped == ca.state.plant_cluster_settings
        assert ungrouped["group_technologies"] is False
        assert ungrouped["tech_groups"] == {}
        assert set(ungrouped["num_clusters"]) == {_PLANT_CC_TECH, standalone_tech}
        assert ca.state.custom_tech_groups == {}
        assert {g["tech_group"] for g in ca.state.plant_groups} == {
            _PLANT_CC_TECH,
            standalone_tech,
        }

    def test_omit_refreshes_yaml_and_excludes_all_aliases_but_not_related_tech(
        self, plant_env
    ):
        ca, elements = plant_env
        alias = "Natural Gas Combined Cycle"
        related_tech = "Natural Gas Fired Combustion Turbine"
        ca.state.plants_df["technology"] = [
            _PLANT_CC_TECH,
            alias,
            related_tech,
            alias,
            related_tech,
        ]
        ca.render_omit_editor()
        ca.on_run_plant_clustering(None)
        before = yaml.safe_load(elements["plantYamlOut"].value)
        assert set(before["num_clusters"]) == {_PLANT_CC_TECH, related_tech}
        cc_units = sum(
            g["n_units"]
            for g in ca.state.plant_groups
            if g["tech_group"] == _PLANT_CC_TECH
        )
        assert cc_units == 3

        elements["omitAvailableList"].selectedOptions = [
            SimpleNamespace(value=_PLANT_CC_TECH)
        ]
        ca.on_omit_move_to_selected(None)

        after = yaml.safe_load(elements["plantYamlOut"].value)
        assert after == ca.state.plant_cluster_settings
        assert set(after["num_clusters"]) == {related_tech}
        assert {g["tech_group"] for g in ca.state.plant_groups} == {related_tech}
        assert ca.state.omit_selected == {_PLANT_CC_TECH}

    def test_omitting_all_technologies_clears_outputs_and_reincluding_one_recovers(
        self, plant_env
    ):
        ca, elements = plant_env
        other_tech = "Natural Gas Fired Combustion Turbine"
        ca.state.plants_df.loc[4, "technology"] = other_tech
        # One cluster per region/technology pair leaves a real split candidate.
        elements["plantBudget"].value = "3"
        ca.render_omit_editor()
        ca.on_run_plant_clustering(None)

        initial_settings = {
            "num_clusters": {_PLANT_CC_TECH: 1, other_tech: 1},
            "group_technologies": False,
            "tech_groups": {},
            "alt_num_clusters": {},
        }
        assert yaml.safe_load(elements["plantYamlOut"].value) == initial_settings
        assert ca.state.plant_cluster_settings == initial_settings
        assert ca.state.plant_candidates

        elements["omitAvailableList"].selectedOptions = [
            SimpleNamespace(value=_PLANT_CC_TECH),
            SimpleNamespace(value=other_tech),
        ]
        ca.on_omit_move_to_selected(None)

        assert elements["plantYamlOut"].value == ""
        assert ca.state.plant_cluster_settings is None
        assert ca.state.plant_groups == []
        assert ca.state.plant_candidates == []
        result = elements["plantResultText"]
        assert result.textContent == (
            "Plant clustering error: No plants found for current model regions"
        )
        assert result.className == "status error"

        elements["omitSelectedList"].selectedOptions = [
            SimpleNamespace(value=_PLANT_CC_TECH)
        ]
        ca.on_omit_move_to_available(None)

        recovered_settings = {
            "num_clusters": {_PLANT_CC_TECH: 1},
            "group_technologies": False,
            "tech_groups": {},
            "alt_num_clusters": {"ba1": {_PLANT_CC_TECH: 2}},
        }
        assert yaml.safe_load(elements["plantYamlOut"].value) == recovered_settings
        assert ca.state.plant_cluster_settings == recovered_settings
        groups = {(g["model_region"], g["tech_group"]) for g in ca.state.plant_groups}
        assert groups == {("ba1", _PLANT_CC_TECH), ("ba2", _PLANT_CC_TECH)}
        assert {
            (g["model_region"], g["tech_group"]) for g in ca.state.plant_candidates
        } == {("ba1", _PLANT_CC_TECH)}
        assert ca.state.omit_selected == {other_tech}
        assert (
            result.textContent
            == "Plant clustering ready: 3 clusters across technologies."
        )
        assert result.className == "status success"

    def test_including_last_omission_refreshes_yaml_without_reapplying_defaults(
        self, plant_env
    ):
        ca, elements = plant_env
        default_omission = "Solar Thermal with Energy Storage"
        ca.state.plants_df.loc[0, "technology"] = default_omission
        ca.render_omit_editor()
        ca.on_run_plant_clustering(None)
        before = yaml.safe_load(elements["plantYamlOut"].value)
        assert set(before["num_clusters"]) == {_PLANT_CC_TECH}
        assert ca.state.omit_selected == {default_omission}

        elements["omitSelectedList"].selectedOptions = [
            SimpleNamespace(value=default_omission)
        ]
        ca.on_omit_move_to_available(None)

        after = yaml.safe_load(elements["plantYamlOut"].value)
        assert after == ca.state.plant_cluster_settings
        assert set(after["num_clusters"]) == {_PLANT_CC_TECH, default_omission}
        assert {g["tech_group"] for g in ca.state.plant_groups} == {
            _PLANT_CC_TECH,
            default_omission,
        }
        assert ca.state.omit_selected == set()


# ---------------------------------------------------------------------------
# ATB picker rebuild on workflow import
#
# Regression coverage for two fixes:
#   1. Imported ATB picker values must be applied while the cascading option
#      lists are rebuilt (year -> tech -> detail -> cost case), otherwise a
#      detail such as "F-Frame CC" has no option yet and the browser resets
#      the select to "".
#   2. The restore path must not reuse populate_atb_picker(), because that
#      form-reset path overwrites restored atbSizeMw / atbOverride* /
#      atbCcsDisposalCost values.
# ---------------------------------------------------------------------------

_ATB_SELECT_IDS = (
    "atbYearSelect",
    "atbTechSelect",
    "atbTechDetailSelect",
    "atbCostCaseSelect",
)

_ATB_STATE_FIELDS = (
    "atb_years",
    "atb_index",
    "atb_load_error",
    "atb_size_map",
    "atb_options",
    "ccs_disposal_cost",
)


class _FakeSelect:
    """Minimal ``<select>`` emulating browser option semantics.

    ``_set_select_options`` writes ``<option value='X' selected>...</option>``
    markup into ``innerHTML``. Assigning that markup must update the visible
    options *and* the selected value exactly as a browser does: the option
    carrying ``selected`` wins, else the first option, else ``""``. Assigning
    ``value`` to a value with no matching option also resets it to ``""``.
    """

    _OPTION_RE = re.compile(r"<option value='([^']*)'([^>]*)>")

    def __init__(self, options=None, value=None):
        self._html = ""
        self._value = ""
        self.options = []
        self.style = MagicMock()
        if options:
            self.innerHTML = "".join(
                f"<option value='{option}'>{option}</option>" for option in options
            )
        if value is not None:
            self.value = value

    @property
    def innerHTML(self):
        return self._html

    @innerHTML.setter
    def innerHTML(self, markup):
        self._html = markup
        options = []
        selected = None
        for raw_value, attributes in self._OPTION_RE.findall(markup or ""):
            option_value = html.unescape(raw_value)
            options.append(option_value)
            if "selected" in attributes.split():
                selected = option_value
        self.options = options
        self._value = (
            selected if selected is not None else (options[0] if options else "")
        )

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, new_value):
        text = "" if new_value is None else str(new_value)
        self._value = text if text in self.options else ""


class _FakeInput:
    def __init__(self, value="", input_type="number"):
        self.value = value
        self.type = input_type
        self.style = MagicMock()


class _FakeContainer:
    def __init__(self, client_width=640):
        self.clientWidth = client_width
        self.innerHTML = ""
        self.attributes = {}

    def setAttribute(self, name, value):
        self.attributes[name] = value


@pytest.fixture
def atb_env(cluster_app, monkeypatch):
    """Route getElementById to a per-test fake element registry.

    Registered IDs return the fakes created by the test; everything else falls
    back to a MagicMock so the rest of ``_restore_workflow_state`` stays a
    no-op, exactly like the module fixture's shared ``js.document`` mock.
    """
    ca = cluster_app
    saved = {name: getattr(ca.state, name) for name in _ATB_STATE_FIELDS}
    elements = {}
    fallbacks = {}

    def get_element(element_id):
        if element_id in elements:
            return elements[element_id]
        # Cache per-ID like the DOM does: repeat lookups of the same element
        # must see values written earlier in the restore.
        if element_id not in fallbacks:
            fallbacks[element_id] = MagicMock()
        return fallbacks[element_id]

    monkeypatch.setattr(ca.document, "getElementById", get_element)
    # render_atb_charts reads window.innerWidth; MagicMock would not int().
    monkeypatch.setattr(ca.window, "innerWidth", 1280, raising=False)

    yield {"ca": ca, "elements": elements}

    for name, value in saved.items():
        setattr(ca.state, name, value)


def _install_startup_picker(
    elements, *, year="2024", tech="Biopower", detail="Dedicated", case="Moderate"
):
    """Create the four ATB selects in their startup/derived-from-index state."""
    elements["atbYearSelect"] = _FakeSelect(["2023", "2024"], value=year)
    elements["atbTechSelect"] = _FakeSelect(["Biopower", "NaturalGas"], value=tech)
    elements["atbTechDetailSelect"] = _FakeSelect([detail], value=detail)
    elements["atbCostCaseSelect"] = _FakeSelect(
        ["Advanced", "Conservative", "Moderate"], value=case
    )


def _atb_index_payload():
    """Year -> tech -> detail -> cost cases, shaped like load_atb_index()."""
    natural_gas = {
        "F-Frame CC": ["Advanced", "Conservative", "Moderate"],
        "H-Frame CC": ["Advanced", "Conservative", "Moderate"],
    }
    return {
        2023: {
            "Biopower": {"Dedicated": ["Moderate", "Advanced"]},
            "NaturalGas": {key: list(value) for key, value in natural_gas.items()},
        },
        2024: {
            "Biopower": {"Dedicated": ["Moderate", "Advanced"]},
            "NaturalGas": {key: list(value) for key, value in natural_gas.items()},
        },
    }


def _recording_render(elements, calls, real=None):
    """Record the picker values visible at render time (and optionally render)."""

    def render(event=None):
        calls.append(
            {element_id: elements[element_id].value for element_id in _ATB_SELECT_IDS}
        )
        if real is not None:
            return real(event)
        return None

    return render


_ATB_IMPORT_FORMS = {
    "atbYearSelect": "2023",
    "atbTechSelect": "NaturalGas",
    "atbTechDetailSelect": "F-Frame CC",
    "atbCostCaseSelect": "Advanced",
}


class TestAtbPickerDefaults:
    """The New Resources technology picker opens on NaturalGas when available."""

    def test_startup_defaults_to_natural_gas_not_first_alphabetical(
        self, atb_env, monkeypatch
    ):
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        # Fresh page load: none of the selects has options yet.
        for element_id in _ATB_SELECT_IDS:
            elements[element_id] = _FakeSelect([], value="")
        ca.state.atb_years = [2023, 2024]
        ca.state.atb_index = _atb_index_payload()
        ca.state.atb_load_error = None

        renders = []
        monkeypatch.setattr(
            ca, "render_atb_charts", _recording_render(elements, renders)
        )
        monkeypatch.setattr(ca, "update_size_field_from_atb_size", MagicMock())
        monkeypatch.setattr(ca, "populate_default_battery_attributes", MagicMock())

        ca.populate_atb_picker()

        # "Biopower" sorts first; the default must still be NaturalGas.
        assert elements["atbTechSelect"].options == ["Biopower", "NaturalGas"]
        assert elements["atbTechSelect"].value == "NaturalGas"

    def test_year_without_natural_gas_falls_back_to_first_technology(
        self, atb_env, monkeypatch
    ):
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        for element_id in _ATB_SELECT_IDS:
            elements[element_id] = _FakeSelect([], value="")
        ca.state.atb_years = [2024]
        ca.state.atb_index = {2024: {"Biopower": {"Dedicated": ["Moderate"]}}}
        ca.state.atb_load_error = None

        monkeypatch.setattr(ca, "render_atb_charts", _recording_render(elements, []))
        monkeypatch.setattr(ca, "update_size_field_from_atb_size", MagicMock())
        monkeypatch.setattr(ca, "populate_default_battery_attributes", MagicMock())

        ca.populate_atb_picker()

        assert elements["atbTechSelect"].options == ["Biopower"]
        assert elements["atbTechSelect"].value == "Biopower"

    def test_existing_valid_selection_is_not_forced_back_to_natural_gas(
        self, atb_env, monkeypatch
    ):
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        _install_startup_picker(elements, year="2024", tech="Biopower")
        ca.state.atb_years = [2023, 2024]
        ca.state.atb_index = _atb_index_payload()
        ca.state.atb_load_error = None

        monkeypatch.setattr(ca, "render_atb_charts", _recording_render(elements, []))
        monkeypatch.setattr(ca, "update_size_field_from_atb_size", MagicMock())
        monkeypatch.setattr(ca, "populate_default_battery_attributes", MagicMock())

        ca.populate_atb_picker()

        assert elements["atbTechSelect"].value == "Biopower"


class TestAtbPickerRebuildOnWorkflowImport:
    def test_import_rebuilds_atb_picker_options_and_redraws_charts(
        self, atb_env, monkeypatch
    ):
        """Imported year/tech/detail/case values survive the rebuild, and the
        charts redraw with those values visible."""
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        _install_startup_picker(elements)
        ca.state.atb_years = [2023, 2024]
        ca.state.atb_index = _atb_index_payload()
        ca.state.atb_load_error = None

        renders = []
        monkeypatch.setattr(
            ca, "render_atb_charts", _recording_render(elements, renders)
        )

        ca._restore_workflow_state(_minimal_manifest(forms=dict(_ATB_IMPORT_FORMS)))

        assert elements["atbYearSelect"].value == "2023"
        assert elements["atbTechSelect"].value == "NaturalGas"
        assert elements["atbTechDetailSelect"].value == "F-Frame CC"
        assert elements["atbCostCaseSelect"].value == "Advanced"
        # The detail list was rebuilt for the imported technology, so the
        # imported detail had an option to select.
        assert elements["atbTechDetailSelect"].options == [
            "F-Frame CC",
            "H-Frame CC",
        ]
        assert renders, "restore must redraw the ATB charts"
        assert renders[-1] == {
            "atbYearSelect": "2023",
            "atbTechSelect": "NaturalGas",
            "atbTechDetailSelect": "F-Frame CC",
            "atbCostCaseSelect": "Advanced",
        }

    def test_import_preserves_atb_size_overrides_and_ccs_cost(
        self, atb_env, monkeypatch
    ):
        """Restored size/override/CCS fields survive the import unchanged and
        the import path never calls populate_atb_picker()."""
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        _install_startup_picker(elements)
        elements["atbSizeMw"] = _FakeInput("100")
        elements["atbOverrideCapex"] = _FakeInput("")
        elements["atbCcsDisposalCost"] = _FakeInput("20")
        ca.state.atb_years = [2023, 2024]
        ca.state.atb_index = _atb_index_payload()
        ca.state.atb_load_error = None
        # If the picker path ran, update_size_field_from_atb_size() would write
        # 500 here and clobber the imported 250.
        ca.state.atb_size_map = {2023: {("NaturalGas", "F-Frame CC"): 500.0}}

        monkeypatch.setattr(ca, "render_atb_charts", MagicMock())
        monkeypatch.setattr(
            ca,
            "populate_atb_picker",
            MagicMock(side_effect=AssertionError("import must not reset the picker")),
        )

        forms = dict(_ATB_IMPORT_FORMS)
        forms.update(
            {"atbSizeMw": "250", "atbOverrideCapex": "777", "atbCcsDisposalCost": "12"}
        )

        ca._restore_workflow_state(_minimal_manifest(forms=forms))

        assert elements["atbSizeMw"].value == "250"
        assert elements["atbOverrideCapex"].value == "777"
        assert elements["atbCcsDisposalCost"].value == "12"

    def test_import_with_empty_atb_index_renders_error_path(self, atb_env, monkeypatch):
        """A missing ATB index still redraws the charts and shows the load
        error text, without clearing state.atb_load_error."""
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        _install_startup_picker(elements)
        container = _FakeContainer(client_width=700)
        elements["atbCharts"] = container
        ca.state.atb_years = []
        ca.state.atb_index = {}
        ca.state.atb_load_error = "ATB index unavailable"

        renders = []
        real_render = ca.render_atb_charts
        monkeypatch.setattr(
            ca,
            "render_atb_charts",
            _recording_render(elements, renders, real=real_render),
        )

        ca._restore_workflow_state(_minimal_manifest())

        assert renders, "restore must redraw even when the ATB index is empty"
        assert "ATB index unavailable" in container.innerHTML
        assert container.attributes.get("aria-busy") == "false"
        assert ca.state.atb_load_error == "ATB index unavailable"
        assert elements["atbYearSelect"].options == ["(no ATB index found)"]

    def test_picker_change_still_rebuilds_cascade_and_renders(
        self, atb_env, monkeypatch
    ):
        """The interactive picker path keeps its form-reset side effects and
        cascade rebuild after the restore path was split out."""
        ca = atb_env["ca"]
        elements = atb_env["elements"]
        # Stale dependent lists: only one detail/case option exists.
        _install_startup_picker(
            elements,
            year="2023",
            tech="NaturalGas",
            detail="Dedicated",
            case="Advanced",
        )
        ca.state.atb_years = [2023, 2024]
        ca.state.atb_index = _atb_index_payload()
        ca.state.atb_load_error = None

        renders = []
        monkeypatch.setattr(
            ca, "render_atb_charts", _recording_render(elements, renders)
        )
        size_updates = MagicMock()
        battery_updates = MagicMock()
        monkeypatch.setattr(ca, "update_size_field_from_atb_size", size_updates)
        monkeypatch.setattr(ca, "populate_default_battery_attributes", battery_updates)

        ca.populate_atb_picker()

        assert elements["atbTechDetailSelect"].options == ["F-Frame CC", "H-Frame CC"]
        assert elements["atbTechDetailSelect"].value == "F-Frame CC"
        assert elements["atbCostCaseSelect"].options == [
            "Advanced",
            "Conservative",
            "Moderate",
        ]
        assert elements["atbCostCaseSelect"].value == "Advanced"
        size_updates.assert_called_once_with()
        battery_updates.assert_called_once_with()
        assert renders[-1] == {
            "atbYearSelect": "2023",
            "atbTechSelect": "NaturalGas",
            "atbTechDetailSelect": "F-Frame CC",
            "atbCostCaseSelect": "Advanced",
        }
