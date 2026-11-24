"""Test that policy settings fields are properly configured and passed through."""

import tempfile
from pathlib import Path

import pytest
from django.test import TestCase
from steeloweb.forms import ModelRunCreateForm


class TestPolicySettingsFields(TestCase):
    """Test policy settings fields in Django form."""

    def test_use_iron_ore_premiums_field_exists(self):
        """Test that use_iron_ore_premiums field exists with correct defaults."""
        form = ModelRunCreateForm()

        # Check field exists
        self.assertIn("use_iron_ore_premiums", form.fields)

        # Check it's a BooleanField
        field = form.fields["use_iron_ore_premiums"]
        self.assertEqual(field.__class__.__name__, "BooleanField")

        # Check default value
        self.assertEqual(field.initial, True)

    def test_include_tariffs_field_exists(self):
        """Test that include_tariffs field exists with correct defaults."""
        form = ModelRunCreateForm()

        # Check field exists
        self.assertIn("include_tariffs", form.fields)

        # Check it's a BooleanField
        field = form.fields["include_tariffs"]
        self.assertEqual(field.__class__.__name__, "BooleanField")

        # Check default value
        self.assertEqual(field.initial, True)

    def test_include_historic_trade_flows_field_defaults_to_on(self):
        """Test that include_historic_trade_flows exists, is a BooleanField and is ticked by default."""
        form = ModelRunCreateForm()

        field = form.fields["include_historic_trade_flows"]
        self.assertEqual(field.__class__.__name__, "BooleanField")
        self.assertEqual(field.initial, True)
        self.assertIn("include_historic_trade_flows", form.Meta.fields)

    @pytest.mark.django_db
    def test_policy_fields_in_form_submission(self):
        """Test that policy fields are included in form submission."""
        from steeloweb.models import DataPreparation, DataPackage

        # Create required data packages and preparation for the test
        core_package, _ = DataPackage.objects.get_or_create(
            name=DataPackage.PackageType.CORE_DATA,
            defaults={
                "version": "1.0.0",
                "source_type": DataPackage.SourceType.LOCAL,
                "source_url": "",
            },
        )
        geo_package, _ = DataPackage.objects.get_or_create(
            name=DataPackage.PackageType.GEO_DATA,
            defaults={
                "version": "1.0.0",
                "source_type": DataPackage.SourceType.LOCAL,
                "source_url": "",
            },
        )

        data_directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (data_directory / "data" / "fixtures").mkdir(parents=True)
        (data_directory / "data" / "fixtures" / "technology_emission_factors.json").write_text(
            '[{"boundary": "rs-inspired"}]'
        )
        (data_directory / "data" / "fixtures" / "scenarios.json").write_text(
            '{"demand": {"BAU": "demand_centers.json"}, "scrap": {"BAU": "suppliers.json"}}'
        )
        # The default power mix needs the default LCOE files a geo-data 3.0.0 preparation holds
        lcoe_dir = data_directory / "data" / "outputs" / "GEO" / "baseload_lcoe"
        lcoe_dir.mkdir(parents=True)
        (lcoe_dir / "optimal_lcoe_wy2024_01MWkm2_cov0p85_2025_2060.nc").write_bytes(b"")
        data_prep = DataPreparation.objects.create(
            name="Test Data Preparation",
            status=DataPreparation.Status.READY,
            core_data_package=core_package,
            geo_data_package=geo_package,
            data_directory=str(data_directory),
        )

        form_data = {
            "start_year": 2025,
            "end_year": 2060,
            "plant_lifetime": 20,  # Required field
            "data_preparation": data_prep.id,  # Required field
            "use_iron_ore_premiums": False,
            "include_tariffs": False,
        }

        form = ModelRunCreateForm(data=form_data)

        # Form should be valid with these fields
        if not form.is_valid():
            print(f"Form errors: {form.errors}")

        self.assertTrue(form.is_valid())

        # Check cleaned data contains our values
        self.assertEqual(form.cleaned_data["use_iron_ore_premiums"], False)
        self.assertEqual(form.cleaned_data["include_tariffs"], False)
