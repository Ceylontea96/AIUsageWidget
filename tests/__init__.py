"""Test package.

Tests take the widget's Claude lock (cli_process.claude_lock) under a name of
their own, so they never wait on, or hold up, a widget running on this PC.
Processes the tests start inherit the name.
"""
import os

os.environ.setdefault('AIUSAGE_CLAUDE_LOCK', f'Local\\AIUsageWidget.ClaudeCode.tests.{os.getpid()}')
