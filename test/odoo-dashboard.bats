#!/usr/bin/env bats

# Runs the Python tests of the Odoo dashboard scripts (scripts/odoo-dashboard/).

setup() {
    load 'test_helper/common-setup'
}

@test "odoo_versions.py tests pass" {
    run python3 "$PROJECT_ROOT/test/odoo-dashboard/test_odoo_versions.py"
    assert_success
}

@test "instances.py tests pass" {
    run python3 "$PROJECT_ROOT/test/odoo-dashboard/test_instances.py"
    assert_success
}

@test "dashboard.py tests pass" {
    run python3 "$PROJECT_ROOT/test/odoo-dashboard/test_dashboard.py"
    assert_success
}
