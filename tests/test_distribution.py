from importlib.metadata import distribution

import reporting_system_sales_analyst


def test_distribution_includes_importable_package() -> None:
    package = distribution("reporting-system-sales-analyst")

    assert package.metadata["Name"] == "reporting-system-sales-analyst"
    assert reporting_system_sales_analyst.__spec__ is not None
