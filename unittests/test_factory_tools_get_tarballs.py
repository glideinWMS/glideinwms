#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2009 Fermi Research Alliance, LLC
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for factory/tools/get_tarballs.py."""

import contextlib
import hashlib
import io
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

from argparse import Namespace
from email.message import Message
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple
from unittest import mock
from urllib.error import HTTPError

import yaml

try:
    import xmlrunner
except ImportError:
    xmlrunner = None

try:
    from glideinwms.unittests.unittest_utils import TestImportError
except ImportError:

    class TestImportError(Exception):
        pass


try:
    from glideinwms.factory.tools import get_tarballs
except ImportError as err:
    raise TestImportError(str(err))


BASE_URL = "https://htcss-downloads.chtc.wisc.edu/tarball/"

# {filename: payload}
Files = Dict[str, bytes]
# {major: {version: {release_dir: Files}}}
Tree = Dict[str, Dict[str, Dict[str, Files]]]
# A get_tarballs config, or one entry of its CONDOR_TARBALL_LIST
ConfigDict = Dict[str, Any]


def tarball_file_name(version: str, os_name: str = "AlmaLinux9") -> str:
    """Return the tarball file name for a version and OS."""
    return f"condor-{version}-x86_64_{os_name}-stripped.tar.gz"


def tarball_content(version: str, os_name: str = "AlmaLinux9") -> bytes:
    """Return the fake content of a tarball."""
    return f"{version}-{os_name}".encode()


def releases(
    *versions: str, rdir: str = "release", oses: Iterable[str] = ("AlmaLinux9",)
) -> Dict[str, Dict[str, Files]]:
    """Build the part of a FakeCondorServer tree for some versions in the same release dir."""
    return {v: {rdir: {tarball_file_name(v, o): tarball_content(v, o) for o in oses}} for v in versions}


class FakeCondorServer:
    """Fake HTCondor tarball website.

    Replaces the urlopen/urlretrieve functions used by get_tarballs.

    Args:
        tree (dict): {major: {version: {release_dir: {filename: payload}}}}.
            A version with an empty dict is listed in the major page but has no release dir.
        bad_checksums (iterable): file names listed in sha256sum.txt with a wrong hash.
        missing_checksums (iterable): file names left out of sha256sum.txt.
    """

    def __init__(self, tree: Tree, bad_checksums: Iterable[str] = (), missing_checksums: Iterable[str] = ()) -> None:
        self.tree = tree
        self.bad_checksums = set(bad_checksums)
        self.missing_checksums = set(missing_checksums)
        self.opened: List[str] = []  # urls passed to urlopen
        self.retrieved: List[str] = []  # urls passed to urlretrieve

    def _parts(self, url: str) -> List[str]:
        assert url.startswith(BASE_URL), url
        return [p for p in url[len(BASE_URL) :].split("/") if p]

    def _not_found(self, url: str) -> HTTPError:
        return HTTPError(url, 404, "Not Found", Message(), None)

    def urlopen(self, url: str) -> io.BytesIO:
        self.opened.append(url)
        parts = self._parts(url)
        if len(parts) == 1 and parts[0] in self.tree:
            # Major version page, e.g. .../tarball/24.0
            links = "".join(f'<a href="{v}/">{v}/</a>\n' for v in self.tree[parts[0]])
            return io.BytesIO(f"<html><body>\n{links}</body></html>".encode())
        if len(parts) == 3:
            # Release dir check, e.g. .../tarball/24.0/24.0.1/release
            major, version, rdir = parts
            if rdir in self.tree.get(major, {}).get(version, {}):
                return io.BytesIO(b"")
        raise self._not_found(url)

    def urlretrieve(self, url: str, filename: str) -> Tuple[str, None]:
        self.retrieved.append(url)
        parts = self._parts(url)
        if len(parts) != 4:
            raise self._not_found(url)
        major, version, rdir, name = parts
        files = self.tree.get(major, {}).get(version, {}).get(rdir)
        if files is None:
            raise self._not_found(url)
        if name == "sha256sum.txt":
            lines = []
            for fname, data in files.items():
                if fname in self.missing_checksums:
                    continue
                if fname in self.bad_checksums:
                    data = b"wrong"
                lines.append(f"{hashlib.sha256(data).hexdigest()}  {fname}\n")
            with open(filename, "w") as fh:
                fh.writelines(lines)
        elif name in files:
            with open(filename, "wb") as fh:
                fh.write(files[name])
        else:
            raise self._not_found(url)
        return filename, None

    def tarballs_retrieved(self) -> List[str]:
        """Return the tarball names downloaded (sha256sum.txt excluded)."""
        return [os.path.basename(u) for u in self.retrieved if not u.endswith("sha256sum.txt")]

    @contextlib.contextmanager
    def patched(self) -> Iterator["FakeCondorServer"]:
        with mock.patch.object(get_tarballs.request, "urlopen", side_effect=self.urlopen):
            with mock.patch.object(get_tarballs.request, "urlretrieve", side_effect=self.urlretrieve):
                yield self


class GetTarballsTestCase(unittest.TestCase):
    """
    Base test class for get_tarballs.

    Provides temporary directories, config file generation and sets up the test context to run main.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = tmp.name
        self.dest = os.path.join(self.tmpdir, "tarballs")
        os.makedirs(self.dest)
        self.xml_out = os.path.join(self.tmpdir, "01-condor-tarballs.xml")
        self.config_path = os.path.join(self.tmpdir, "get_tarballs.yaml")
        env_patch = mock.patch.dict(os.environ, {"GET_TARBALLS_CONFIG": self.config_path})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def base_config(self, condor_tarball_list: List[ConfigDict]) -> ConfigDict:
        """Return a config dict."""
        return {
            "DESTINATION_DIR": self.dest,
            "TARBALL_BASE_URL": BASE_URL,
            "DEFAULT_TARBALL_VERSION": ["24.0.x"],
            "CONDOR_TARBALL_LIST": condor_tarball_list,
            "FILENAME_LIST": [tarball_file_name("{version}")],
            "OS_MAP": {
                "AlmaLinux9": "rhel9,linux-rhel9",
                "CentOS7": "rhel7,linux-rhel7",
                "AlmaLinux10": "rhel10,linux-rhel10",
            },
            "ARCH_MAP": {"x86_64": "default"},
            "XML_OUT": self.xml_out,
        }

    def write_config(self, cfg: ConfigDict) -> None:
        with open(self.config_path, "w") as fh:
            yaml.safe_dump(cfg, fh)

    def run_main(
        self, server: Optional[FakeCondorServer] = None, checklatest: bool = False, verbose: bool = False
    ) -> Tuple[int, str]:
        """Run get_tarballs.main(). Return (exit code, stdout)."""
        out = io.StringIO()
        opts = Namespace(verbose=verbose, checklatest=checklatest)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(get_tarballs, "parse_opts", return_value=opts))
            stack.enter_context(contextlib.redirect_stdout(out))
            if server is not None:
                stack.enter_context(server.patched())
            exit_code = get_tarballs.main()
        return exit_code, out.getvalue()

    def xml_versions(self) -> Dict[str, str]:
        """Return {tarball file name: version attribute} from XML_OUT."""
        root = ET.parse(self.xml_out).getroot()
        return {os.path.basename(t.attrib["tar_file"]): t.attrib["version"] for t in root.findall(".//condor_tarball")}

    def xml_release_versions(self) -> Set[str]:
        """Return the set of release versions in XML_OUT."""
        return {name.split("-")[1] for name in self.xml_versions()}


class TestConfig(GetTarballsTestCase):
    """Config loading and validation."""

    def setup_config(self, cfg: ConfigDict) -> get_tarballs.Config:
        """Writes the config file with `cfg` values and returns the loaded config."""
        self.write_config(cfg)
        return get_tarballs.Config()

    def test_missing_file_exits_1(self) -> None:
        """Running main without setting up the config file should result in exit code 1."""
        exit_code, out = self.run_main()
        self.assertEqual(exit_code, 1)
        self.assertIn("does not exist", out)

    def test_latest_in_whitelist_becomes_download_latest(self) -> None:
        """Setting "latest" in WHITELIST implies `DOWNLOAD_LATEST: 1`."""
        conf = self.setup_config(self.base_config([{"MAJOR_VERSION": "24.0", "WHITELIST": ["24.0.1", "latest"]}]))
        major = conf["CONDOR_TARBALL_LIST"][0]
        self.assertEqual(major["DOWNLOAD_LATEST"], 1)
        self.assertEqual(major["WHITELIST"], ["24.0.1"])

    def test_download_latest_becomes_int(self) -> None:
        """Should turn DOWNLOAD_LATEST into the number of latest releases to download."""
        cases = [
            ({}, 0),
            ({"DOWNLOAD_LATEST": False}, 0),
            ({"DOWNLOAD_LATEST": True}, 1),
            ({"DOWNLOAD_LATEST": 0}, 0),
            ({"DOWNLOAD_LATEST": 10}, 10),
            ({"DOWNLOAD_LATEST": 10, "WHITELIST": ["latest"]}, 10),
            ({"DOWNLOAD_LATEST": False, "WHITELIST": ["latest"]}, 1),
        ]
        for major_dict, expected in cases:
            with self.subTest(major_dict=major_dict):
                conf = self.setup_config(self.base_config([{"MAJOR_VERSION": "24.0", **major_dict}]))
                self.assertEqual(conf["CONDOR_TARBALL_LIST"][0]["DOWNLOAD_LATEST"], expected)

    def test_download_latest_invalid_exits_6(self) -> None:
        """Should exit with code 6 if DOWNLOAD_LATEST is not a bool or a non-negative integer."""
        for value in [-1, "10", 1.5, None, "true", "True", "false", "False"]:
            with self.subTest(value=value):
                self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", "DOWNLOAD_LATEST": value}]))
                exit_code, out = self.run_main()
                self.assertEqual(exit_code, 6, out)
                self.assertIn("DOWNLOAD_LATEST", out)

    def test_default_tarball_valid_forms(self) -> None:
        """Should parse all valid DEFAULT_TARBALL_VERSION forms."""
        for value in ["24.0", "24.0.3", "24.x", "24.0.x"]:
            with self.subTest(value=value):
                cfg = self.base_config([{"MAJOR_VERSION": "24.0"}])
                cfg["DEFAULT_TARBALL_VERSION"] = [value]
                self.assertEqual(self.setup_config(cfg)["DEFAULT_TARBALL_VERSION"], [value])

    def test_default_tarball_missing_exits_6(self) -> None:
        """Should exit with code 6 if DEFAULT_TARBALL_VERSION is not provided."""
        cfg = self.base_config([{"MAJOR_VERSION": "24.0"}])
        del cfg["DEFAULT_TARBALL_VERSION"]
        self.write_config(cfg)
        exit_code, out = self.run_main()
        self.assertEqual(exit_code, 6, out)

    def test_default_tarball_invalid_exits_6(self) -> None:
        """Should reject invalid DEFAULT_TARBALL_VERSION forms."""
        for value in [[], ["latest"], ["24.0.3.x"], ["24"], [24.0], "foo"]:
            with self.subTest(value=value):
                cfg = self.base_config([{"MAJOR_VERSION": "24.0"}])
                cfg["DEFAULT_TARBALL_VERSION"] = value
                self.write_config(cfg)
                exit_code, out = self.run_main()
                self.assertEqual(exit_code, 6, out)


class TestReleaseParsing(GetTarballsTestCase):
    """TarballManager builds the release list from the major version page."""

    def manager(self, server: FakeCondorServer, major: str) -> get_tarballs.TarballManager:
        with server.patched(), contextlib.redirect_stdout(io.StringIO()):
            return get_tarballs.TarballManager(BASE_URL + major, [], self.dest)

    def test_releases_sorted_by_version(self) -> None:
        """Should sort releases by version number, not as strings."""
        server = FakeCondorServer({"24.0": releases("24.0.10", "24.0.2", "24.0.9")})
        manager = self.manager(server, "24.0")
        self.assertEqual(manager.releases, ["24.0.2", "24.0.9", "24.0.10"])
        self.assertEqual(manager.latest_version, "24.0.10")
        self.assertEqual(manager.release_dirs, {v: "release" for v in manager.releases})

    def test_lts_series_ignores_beta_dirs(self) -> None:
        """Should only use release dirs for LTS (x.0) series."""
        tree = {"24.0": {**releases("24.0.1"), **releases("24.0.2", rdir="beta"), "24.0.3": {}}}
        server = FakeCondorServer(tree)
        manager = self.manager(server, "24.0")
        self.assertEqual(manager.releases, ["24.0.1"])
        self.assertFalse(any(u.endswith(("/beta", "/update")) for u in server.opened))

    def test_feature_series_falls_back_to_beta_then_update(self) -> None:
        """Should fall back to beta, then update dirs for feature (x.x) series."""
        tree = {
            "24.x": {
                **releases("24.1.0"),
                **releases("24.2.1", rdir="beta"),
                **releases("24.3.0", rdir="update"),
                "24.4.0": {},
            }
        }
        manager = self.manager(FakeCondorServer(tree), "24.x")
        self.assertEqual(manager.releases, ["24.1.0", "24.2.1", "24.3.0"])
        self.assertEqual(manager.release_dirs, {"24.1.0": "release", "24.2.1": "beta", "24.3.0": "update"})
        self.assertEqual(manager.latest_version, "24.3.0")

    def test_no_releases(self) -> None:
        """Should have no releases and no latest version when no release dir exists."""
        manager = self.manager(FakeCondorServer({"24.0": {"24.0.1": {}}}), "24.0")
        self.assertEqual(manager.releases, [])
        self.assertIsNone(manager.latest_version)

    def test_missing_major_page(self) -> None:
        """Should have no releases and no latest version when the major page does not exist."""
        manager = self.manager(FakeCondorServer({}), "26.x")
        self.assertEqual(manager.releases, [])
        self.assertIsNone(manager.latest_version)

    def test_other_http_errors_are_raised(self) -> None:
        """Should raise HTTP errors other than 404 on the major page."""
        error = HTTPError(BASE_URL + "24.0", 500, "Server Error", Message(), None)
        with mock.patch.object(get_tarballs.request, "urlopen", side_effect=error):
            with self.assertRaises(HTTPError):
                get_tarballs.TarballManager(BASE_URL + "24.0", [], self.dest)


class TestVersionSelection(GetTarballsTestCase):
    """Which versions `main` downloads and puts in the XML, given WHITELIST / BLACKLIST / latest."""

    def setUp(self) -> None:
        super().setUp()
        self.server = FakeCondorServer({"24.0": releases("24.0.1", "24.0.2", "24.0.3", "24.0.4")})

    def run_with(self, major_dict: ConfigDict) -> Tuple[int, str]:
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", **major_dict}]))
        return self.run_main(self.server)

    def assert_selected(self, major_dict: ConfigDict, expected_versions: Iterable[str]) -> None:
        exit_code, out = self.run_with(major_dict)
        self.assertEqual(exit_code, 0, out)
        self.assertEqual(self.xml_release_versions(), set(expected_versions))

    def test_whitelist_only(self) -> None:
        """Should download only the WHITELIST versions."""
        self.assert_selected({"WHITELIST": ["24.0.1", "24.0.3"]}, ["24.0.1", "24.0.3"])

    def test_whitelist_with_latest(self) -> None:
        """Should download the WHITELIST versions plus the latest one."""
        self.assert_selected({"WHITELIST": ["24.0.1", "latest"]}, ["24.0.1", "24.0.4"])

    def test_download_latest_only(self) -> None:
        """Should download only the latest version with `DOWNLOAD_LATEST: True`."""
        self.assert_selected({"DOWNLOAD_LATEST": True}, ["24.0.4"])

    def test_no_lists_downloads_all(self) -> None:
        """Should download all versions when there is no WHITELIST or BLACKLIST."""
        self.assert_selected({}, ["24.0.1", "24.0.2", "24.0.3", "24.0.4"])

    def test_blacklist_without_whitelist(self) -> None:
        """Should download all versions except the BLACKLIST ones."""
        self.assert_selected({"BLACKLIST": ["24.0.2"]}, ["24.0.1", "24.0.3", "24.0.4"])

    def test_blacklist_ignored_with_whitelist(self) -> None:
        """Should ignore BLACKLIST when WHITELIST is set."""
        self.assert_selected({"WHITELIST": ["24.0.2"], "BLACKLIST": ["24.0.2"]}, ["24.0.2"])

    def test_missing_whitelisted_version_exits_5(self) -> None:
        """Should exit with code 5 if a WHITELIST version is not on the server."""
        exit_code, out = self.run_with({"WHITELIST": ["24.0.9"]})
        self.assertEqual(exit_code, 5)
        self.assertIn("24.0.9", out)

    def test_download_latest_n(self) -> None:
        """Should download the latest N versions with `DOWNLOAD_LATEST: N`."""
        self.assert_selected({"DOWNLOAD_LATEST": 3}, ["24.0.2", "24.0.3", "24.0.4"])

    def test_download_latest_n_with_whitelist(self) -> None:
        """Should download the WHITELIST versions plus the latest N."""
        self.assert_selected({"WHITELIST": ["24.0.1"], "DOWNLOAD_LATEST": 2}, ["24.0.1", "24.0.3", "24.0.4"])

    def test_download_latest_n_with_latest_in_whitelist(self) -> None:
        """Should download the latest N when both "latest" and `DOWNLOAD_LATEST: N` are set."""
        self.assert_selected({"WHITELIST": ["latest"], "DOWNLOAD_LATEST": 3}, ["24.0.2", "24.0.3", "24.0.4"])

    def test_download_latest_n_more_than_available(self) -> None:
        """Should download all versions and warn if there are fewer than N."""
        exit_code, out = self.run_with({"DOWNLOAD_LATEST": 10})
        self.assertEqual(exit_code, 0, out)
        self.assertEqual(self.xml_release_versions(), {"24.0.1", "24.0.2", "24.0.3", "24.0.4"})
        self.assertIn("WARNING: DOWNLOAD_LATEST is 10, but only 4 releases are available", out)


class TestMajorWithoutReleases(GetTarballsTestCase):
    """Handling manjor versions with no releases."""

    MAJORS = ("25.0", "26.0")

    def setUp(self) -> None:
        super().setUp()
        # 26.0 has a page but no release directories, 25.0 is not listed therefore it doesn't have a page
        self.server = FakeCondorServer({"24.0": releases("24.0.1", "24.0.2"), "26.0": {"26.0.1": {}}})

    def run_with(self, major: str, major_dict: ConfigDict, checklatest: bool = False) -> Tuple[int, str]:
        """Run main with 24.0 (all releases) and `major` configured with `major_dict`."""
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0"}, {"MAJOR_VERSION": major, **major_dict}]))
        return self.run_main(self.server, checklatest=checklatest)

    def assert_skipped(self, major_dict: ConfigDict) -> None:
        for major in self.MAJORS:
            with self.subTest(major=major):
                exit_code, out = self.run_with(major, major_dict)
                self.assertEqual(exit_code, 0, out)
                self.assertIn(f"WARNING: No release found at {BASE_URL}{major}, skipping major version {major}", out)
                self.assertEqual(self.xml_release_versions(), {"24.0.1", "24.0.2"})

    def assert_whitelist_exits_5(self, major_dict: ConfigDict) -> None:
        """Whitelist `<major>.1` on top of `major_dict` and expect exit code 5."""
        for major in self.MAJORS:
            with self.subTest(major=major):
                exit_code, out = self.run_with(major, {"WHITELIST": [f"{major}.1"], **major_dict})
                self.assertEqual(exit_code, 5, out)
                self.assertIn(f"You put {major}.1 in the WHITELIST", out)

    def test_skipped_with_download_latest(self) -> None:
        """Should skip the major with a warning when only DOWNLOAD_LATEST is set."""
        self.assert_skipped({"DOWNLOAD_LATEST": 3})

    def test_skipped_without_lists(self) -> None:
        """Should skip the major with a warning when there is no WHITELIST or BLACKLIST."""
        self.assert_skipped({})

    def test_skipped_with_blacklist(self) -> None:
        """Should skip the major with a warning when only BLACKLIST is set."""
        self.assert_skipped({"BLACKLIST": ["25.0.1"]})

    def test_whitelisted_version_exits_5(self) -> None:
        """Should exit with code 5 when a specific version is whitelisted."""
        self.assert_whitelist_exits_5({})

    def test_whitelisted_version_with_download_latest_exits_5(self) -> None:
        """Should exit with code 5 when a specific version is whitelisted, even with DOWNLOAD_LATEST."""
        self.assert_whitelist_exits_5({"DOWNLOAD_LATEST": 3})

    def test_checklatest_skips_major(self) -> None:
        """Should skip the major with a warning with --checklatest."""
        for major in self.MAJORS:
            with self.subTest(major=major):
                self.assertEqual(self.run_with(major, {"DOWNLOAD_LATEST": 1})[0], 0)
                exit_code, out = self.run_with(major, {"DOWNLOAD_LATEST": 1}, checklatest=True)
                self.assertEqual(exit_code, 0, out)
                self.assertIn(f"skipping major version {major}", out)


class TestDownloads(GetTarballsTestCase):
    """Handling of checksums, existing files and missing files."""

    def download(
        self, server: FakeCondorServer, version: str, oses: Iterable[str] = ("AlmaLinux9",)
    ) -> Tuple[get_tarballs.TarballManager, str]:
        filenames = [tarball_file_name("{version}", o) for o in oses]
        out = io.StringIO()
        with server.patched(), contextlib.redirect_stdout(out):
            manager = get_tarballs.TarballManager(BASE_URL + "24.0", filenames, self.dest)
            manager.download_tarballs(version)
        return manager, out.getvalue()

    def dest_path(self, version: str, os_name: str = "AlmaLinux9") -> str:
        return os.path.join(self.dest, tarball_file_name(version, os_name))

    def read_dest(self, version: str) -> bytes:
        with open(self.dest_path(version), "rb") as fh:
            return fh.read()

    def test_download_ok(self) -> None:
        """Should download a tarball and verify its checksum."""
        server = FakeCondorServer({"24.0": releases("24.0.1")})
        manager, _ = self.download(server, "24.0.1")
        self.assertEqual(manager.downloaded_files, [self.dest_path("24.0.1")])
        self.assertEqual(self.read_dest("24.0.1"), tarball_content("24.0.1"))

    def test_existing_file_with_good_checksum_is_skipped(self) -> None:
        """Should not download again a local file with a good checksum."""
        with open(self.dest_path("24.0.1"), "wb") as fh:
            fh.write(tarball_content("24.0.1"))
        server = FakeCondorServer({"24.0": releases("24.0.1")})
        manager, _ = self.download(server, "24.0.1")
        self.assertEqual(manager.downloaded_files, [self.dest_path("24.0.1")])
        self.assertEqual(server.tarballs_retrieved(), [])

    def test_existing_file_with_bad_checksum_is_downloaded_again(self) -> None:
        """Should download again a local file with a bad checksum."""
        with open(self.dest_path("24.0.1"), "wb") as fh:
            fh.write(b"corrupted content")
        server = FakeCondorServer({"24.0": releases("24.0.1")})
        manager, out = self.download(server, "24.0.1")
        self.assertIn("Re-downloading", out)
        self.assertEqual(server.tarballs_retrieved(), [tarball_file_name("24.0.1")])
        self.assertEqual(manager.downloaded_files, [self.dest_path("24.0.1")])
        self.assertEqual(self.read_dest("24.0.1"), tarball_content("24.0.1"))

    def test_missing_tarball_is_skipped(self) -> None:
        """Should skip tarballs that are not on the server."""
        server = FakeCondorServer({"24.0": releases("24.0.1", oses=("AlmaLinux9",))})
        manager, _ = self.download(server, "24.0.1", oses=("AlmaLinux9", "AlmaLinux10"))
        self.assertEqual(manager.downloaded_files, [self.dest_path("24.0.1")])
        self.assertFalse(os.path.exists(self.dest_path("24.0.1", "AlmaLinux10")))

    def test_bad_checksum_is_not_used(self) -> None:
        """Should not use a tarball whose checksum does not match."""
        server = FakeCondorServer({"24.0": releases("24.0.1")}, bad_checksums=[tarball_file_name("24.0.1")])
        manager, out = self.download(server, "24.0.1")
        self.assertIn("Checksum verification failed", out)
        self.assertEqual(manager.downloaded_files, [])

    def test_missing_checksum_downloads_but_is_not_used(self) -> None:
        """Should download but not use a tarball missing from sha256sum.txt."""
        server = FakeCondorServer({"24.0": releases("24.0.1")}, missing_checksums=[tarball_file_name("24.0.1")])
        manager, out = self.download(server, "24.0.1")
        self.assertIn("checksum not available", out)
        self.assertTrue(os.path.exists(self.dest_path("24.0.1")))
        self.assertEqual(manager.downloaded_files, [])


class TestXml(GetTarballsTestCase):
    """XML output: aliases, default selection, write errors."""

    def test_xml_line_format(self) -> None:
        """Should write the XML file in the expected format."""
        server = FakeCondorServer({"24.0": releases("24.0.1")})
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0"}]))
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 0, out)
        with open(self.xml_out) as fh:
            xml_text = fh.read()
        tar_file = os.path.join(self.dest, tarball_file_name("24.0.1"))
        expected = f"""
<glidein>
   <condor_tarballs>
      <condor_tarball arch="default" os="rhel9,linux-rhel9" tar_file="{tar_file}" version="24.0.1,24.0.x,default"/>
   </condor_tarballs>
</glidein>
""".lstrip()
        self.assertEqual(xml_text, expected)

    def test_alias_on_latest_selected_version(self) -> None:
        """Should add the alias (24.0.x, 24.x) to the newest selected version."""
        server = FakeCondorServer(
            {
                "24.0": releases("24.0.1", "24.0.2", "24.0.3"),
                "24.x": releases("24.1.0", "24.2.0"),
            }
        )
        self.write_config(
            self.base_config(
                [
                    {"MAJOR_VERSION": "24.0", "WHITELIST": ["24.0.1", "24.0.2"]},
                    {"MAJOR_VERSION": "24.x"},
                ]
            )
        )
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 0, out)
        self.assertEqual(
            self.xml_versions(),
            {
                tarball_file_name("24.0.1"): "24.0.1",
                tarball_file_name("24.0.2"): "24.0.2,24.0.x,default",
                tarball_file_name("24.1.0"): "24.1.0",
                tarball_file_name("24.2.0"): "24.2.0,24.x",
            },
        )

    def test_alias_skips_blacklisted_versions(self) -> None:
        """Should add the alias to the newest version that is not blacklisted."""
        server = FakeCondorServer({"24.0": releases("24.0.1", "24.0.2", "24.0.3")})
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", "BLACKLIST": ["24.0.3"]}]))
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 0, out)
        self.assertEqual(
            self.xml_versions(),
            {
                tarball_file_name("24.0.1"): "24.0.1",
                tarball_file_name("24.0.2"): "24.0.2,24.0.x,default",
            },
        )

    def test_one_default_per_os_arch_in_priority_order(self) -> None:
        """Should mark one default per OS/arch, following DEFAULT_TARBALL_VERSION order."""
        server = FakeCondorServer(
            {
                "23.0": releases("23.0.28", oses=("CentOS7", "AlmaLinux10")),
                "24.0": releases("24.0.22", oses=("AlmaLinux10",)),
            }
        )
        cfg = self.base_config(
            [
                {"MAJOR_VERSION": "23.0", "WHITELIST": ["23.0.28", "latest"]},
                {"MAJOR_VERSION": "24.0", "WHITELIST": ["24.0.22", "latest"]},
            ]
        )
        cfg["DEFAULT_TARBALL_VERSION"] = ["24.0.22", "23.0.28"]
        cfg["FILENAME_LIST"] = [
            tarball_file_name("{version}", "CentOS7"),
            tarball_file_name("{version}", "AlmaLinux10"),
        ]
        self.write_config(cfg)
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 0, out)
        self.assertEqual(
            self.xml_versions(),
            {
                tarball_file_name("23.0.28", "CentOS7"): "23.0.28,23.0.x,default",
                tarball_file_name("23.0.28", "AlmaLinux10"): "23.0.28,23.0.x",
                tarball_file_name("24.0.22", "AlmaLinux10"): "24.0.22,24.0.x,default",
            },
        )

    def test_default_by_alias(self) -> None:
        """Should pick the default by alias, following DEFAULT_TARBALL_VERSION order."""
        server = FakeCondorServer({"24.0": releases("24.0.1", "24.0.2"), "24.x": releases("24.1.0")})
        cfg = self.base_config([{"MAJOR_VERSION": "24.0"}, {"MAJOR_VERSION": "24.x"}])
        cfg["DEFAULT_TARBALL_VERSION"] = ["24.x", "24.0.x"]
        self.write_config(cfg)
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 0, out)
        self.assertEqual(
            self.xml_versions(),
            {
                tarball_file_name("24.0.1"): "24.0.1",
                tarball_file_name("24.0.2"): "24.0.2,24.0.x",
                tarball_file_name("24.1.0"): "24.1.0,24.x,default",
            },
        )

    def test_warning_when_no_default_found(self) -> None:
        """Should warn when no tarball matches DEFAULT_TARBALL_VERSION."""
        server = FakeCondorServer({"24.0": releases("24.0.1")})
        cfg = self.base_config([{"MAJOR_VERSION": "24.0"}])
        cfg["DEFAULT_TARBALL_VERSION"] = ["23.0.x"]
        self.write_config(cfg)
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 0)
        self.assertIn("WARNING: None of the configured DEFAULT_TARBALL_VERSION", out)
        self.assertEqual(self.xml_versions(), {tarball_file_name("24.0.1"): "24.0.1,24.0.x"})

    def test_unwritable_xml_out_exits_2(self) -> None:
        """Should exit with code 2 if XML_OUT cannot be written."""
        server = FakeCondorServer({"24.0": releases("24.0.1")})
        cfg = self.base_config([{"MAJOR_VERSION": "24.0"}])
        cfg["XML_OUT"] = os.path.join(self.tmpdir, "missing-dir", "out.xml")
        self.write_config(cfg)
        exit_code, out = self.run_main(server)
        self.assertEqual(exit_code, 2)
        self.assertIn("Cannot write file", out)


class TestCheckLatest(GetTarballsTestCase):
    """Running `main` with the `--checklatest` flag."""

    def setUp(self) -> None:
        super().setUp()
        self.server = FakeCondorServer({"24.0": releases("24.0.1", "24.0.2")})

    def test_missing_xml_exits_3(self) -> None:
        """Should exit with code 3 with --checklatest if XML_OUT does not exist."""
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", "WHITELIST": ["latest"]}]))
        exit_code, out = self.run_main(self.server, checklatest=True)
        self.assertEqual(exit_code, 3)
        self.assertIn("Cannot find tarball xml file", out)

    def test_up_to_date_then_new_release(self) -> None:
        """Should exit with code 0 when up to date, and 4 after a new release."""
        # Config setup and first run
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", "WHITELIST": ["latest"]}]))
        self.assertEqual(self.run_main(self.server)[0], 0)

        exit_code, out = self.run_main(self.server, checklatest=True)
        self.assertEqual(exit_code, 0, out)
        self.assertIn("All tarballs are up to date", out)

        self.server.tree["24.0"].update(releases("24.0.3"))
        exit_code, out = self.run_main(self.server, checklatest=True)
        self.assertEqual(exit_code, 4, out)
        self.assertIn("24.0.3", out)

    def test_major_without_latest_is_not_checked(self) -> None:
        """Should not check majors without `DOWNLOAD_LATEST` with --checklatest."""
        # Config setup and first run
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", "WHITELIST": ["24.0.2"]}]))
        self.assertEqual(self.run_main(self.server)[0], 0)

        self.server.tree["24.0"].update(releases("24.0.3"))
        exit_code, out = self.run_main(self.server, checklatest=True)
        self.assertEqual(exit_code, 0, out)

    def test_download_latest_n_is_checked(self) -> None:
        """Should exit with code 4 with --checklatest after a new release when `DOWNLOAD_LATEST: N` is set."""
        self.write_config(self.base_config([{"MAJOR_VERSION": "24.0", "DOWNLOAD_LATEST": 2}]))
        self.assertEqual(self.run_main(self.server)[0], 0)

        self.server.tree["24.0"].update(releases("24.0.3"))
        exit_code, out = self.run_main(self.server, checklatest=True)
        self.assertEqual(exit_code, 4, out)


if __name__ == "__main__":
    if xmlrunner is not None:
        unittest.main(testRunner=xmlrunner.XMLTestRunner(output="unittests-reports"))
    else:
        unittest.main()
