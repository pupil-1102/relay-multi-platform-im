"""Test package.

Made a package so ``backend.tests.fakes`` is importable from the test modules;
without it pytest imports the test files as top-level modules and the shared
doubles cannot be shared.
"""
