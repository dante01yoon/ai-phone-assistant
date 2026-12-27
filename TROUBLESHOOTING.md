# Troubleshooting

This guide covers common problems when setting up and running the self hosted AI phone assistant.

## Configuration is not loaded

Copy .env.example and config.example.yaml to local configuration files, fill in your own values and restart the service after changing them. Never commit real Twilio, Gemini or phone credentials.

## Calls do not connect

Check Twilio account status, phone number configuration, webhook URLs and whether your server is reachable from the public internet where required. Review logs for provider error codes before changing Asterisk settings.

## Asterisk or audio problems

Confirm the deploy and scripts setup completed without errors, check that required ports are open in your environment and test with a simple call before testing phone menus or hold handling.

## The assistant does not respond as expected

Check model provider credentials and quotas, language settings for English or Korean, and logs around speech recognition and response generation. Try a short scripted call to isolate menu navigation from audio quality problems.

## Local development problems

Use the Python version and commands named in pyproject.toml, the Makefile and CONTRIBUTING.md. Run the tests folder checks after configuration or code changes.

## Still stuck?

Search existing GitHub issues first. If you open a new issue, include your operating system, deployment method, relevant log lines with secrets and phone numbers removed, expected behaviour and actual behaviour.
