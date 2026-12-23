import pytest


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()

    setattr(item, f"rep_{report.when}", report)
    if report.failed:
        failed_modules = getattr(item.session, "_failed_modules", None)
        if failed_modules is None:
            failed_modules = set()
            setattr(item.session, "_failed_modules", failed_modules)
        if getattr(item, "module", None) is not None:
            failed_modules.add(item.module)

    if report.when == "call" and hasattr(item, "_testcase"):
        item._testcase.did_pass = report.passed
