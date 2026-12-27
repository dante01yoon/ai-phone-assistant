# Frequently Asked Questions

## What does ai-phone-assistant do?

It is a self-hosted AI phone assistant that screens calls, works through phone menus, waits on hold, and connects you when a person answers. It uses Asterisk, Twilio, and Gemini Live, with English and Korean support. It is a developer preview.

## Where should I start?

Read `README.md` first. Then review `.env.example` and `config.example.yaml` so that local configuration matches the services you plan to use. The `deploy` and `scripts` directories contain deployment and helper material.

## What external services are involved?

The project description names Asterisk for telephony, Twilio for phone connectivity, and Gemini Live for the live AI conversation. Check the README for the current setup requirements and any account or billing prerequisites for those services.

## How should secrets be handled?

Keep API keys, Twilio credentials, phone numbers, and call recordings out of committed files and public issues. Use local environment configuration or a deployment secret store, and redact logs before sharing them.

## Why does a call not connect?

Confirm that Asterisk and the assistant process are running, that Twilio webhooks can reach your deployment, and that the configured phone numbers are correct. Check service logs for authentication, network, and webhook errors before changing call flow code.

## Why does the assistant misunderstand a phone menu?

Phone menus vary in wording, timing, and audio quality. Test with a short menu, check language settings, and review the transcript or logs for the point where the assistant chose the wrong option. Report the menu wording without including private account details.

## How should I report a problem?

Search existing issues before opening a new one. Include your operating system, Python version, deployment method, relevant configuration with secrets removed, redacted logs, the call flow you tested, and the result you expected. Do not include recordings or transcripts that contain private information.
