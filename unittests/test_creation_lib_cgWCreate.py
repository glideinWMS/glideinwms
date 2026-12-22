#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2009 Fermi Research Alliance, LLC
# SPDX-License-Identifier: Apache-2.0

"""
Unit test of glideinwms/creation/lib/cgWCreate.py
"""

import unittest

from copy import deepcopy

from glideinwms.creation.lib.cgWCreate import GlideinSubmitDictFile
from glideinwms.creation.lib.factoryXmlConfig import parse

XML = "fixtures/factory/glideinWMS.xml"


# pylint: disable=maybe-no-member


class TestGlideinSubmitDictFile(unittest.TestCase):
    def setUp(self):
        self.conf = parse(XML)
        self.entry_name = "TEST_SITE_1"
        self.entry = None
        for entr in self.conf.get_entries():
            if self.entry_name == entr.getName():
                self.entry = entr

        self.gsdf = GlideinSubmitDictFile("fixtures/factory/work-dir", self.entry_name)

    def test_populate(self):
        self.gsdf.populate("an_exe", self.entry_name, self.conf, self.entry)

    def test_populate_standard_grid(self):
        rsl = "rsl"
        auth_method = "you look trustworthy, go ahead"
        gridtype = "gt2"
        entry_enabled = "True"
        try:
            self.gsdf.populate_standard_grid(rsl, auth_method, gridtype, entry_enabled, self.entry_name, [])
            assert False  # Should have thrown RunTimeError!!
        except RuntimeError:
            pass

    def _populate_for_gridtype(self, gridtype):
        """Generate submit attributes for a selected batch grid type."""
        entry = deepcopy(self.entry)
        entry["gridtype"] = gridtype

        gsdf = GlideinSubmitDictFile(
            "fixtures/factory/work-dir", self.entry_name
        )
        gsdf.populate("an_exe", self.entry_name, self.conf, entry)
        return gsdf

    def test_batch_iri_grid_resource(self):
        """IRI must not inherit BOSCO SSH resource arguments."""
        gsdf = self._populate_for_gridtype("batch iri")

        self.assertEqual(gsdf.get("Grid_Resource"), "batch iri")
        self.assertEqual(gsdf.get("Universe"), "grid")

    def test_batch_bosco_grid_resource(self):
        """Non-IRI batch submission must retain BOSCO syntax."""
        gsdf = self._populate_for_gridtype("batch pbs")

        resource = gsdf.get("Grid_Resource")
        gatekeeper = self.entry["gatekeeper"].split("@")[-1]

        self.assertEqual(
            resource,
            "batch pbs $ENV(GRID_RESOURCE_OPTIONS)  "
            "$ENV(GLIDEIN_REMOTE_USERNAME)@" + gatekeeper,
        )

    def test_batch_proxy_handling(self):
        """IRI and BOSCO must retain the existing proxy settings."""
        for gridtype in ("batch iri", "batch pbs"):
            with self.subTest(gridtype=gridtype):
                gsdf = self._populate_for_gridtype(gridtype)

                self.assertIn(
                    "$ENV(X509_USER_PROXY:/dev/null)",
                    gsdf.get("transfer_Input_files"),
                )
                self.assertIn(
                    "$ENV(X509_USER_PROXY:/dev/null)",
                    gsdf.get("encrypt_Input_files"),
                )
                self.assertIn(
                    "X509_USER_PROXY=$ENV(X509_USER_PROXY_BASENAME)",
                    gsdf.get("environment"),
                )

# pylint: enable=maybe-no-member

if __name__ == "__main__":
    unittest.main()
