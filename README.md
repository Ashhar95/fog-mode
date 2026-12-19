# Fog Mode

Fog Mode watches a two-leg train journey. It alerts you once, with a backup service, when a delay on the first train puts your connection at risk.

## Quick start (no AWS account needed)

Needs Docker Desktop and the AWS CLI.

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy-local.ps1
```

Then open `index.html` in your browser. See [Run locally](#run-locally-no-aws-account-localstack--docker) for details, or [Deploy](#deploy) to put it on real AWS with SAM CLI.

## Built with

AWS SAM, AWS Lambda (Python 3.12) with a Function URL, Amazon DynamoDB, Amazon SNS, Amazon EventBridge (5-minute schedule), SAM CLI and LocalStack.

## How it works

| Piece | What it does |
| --- | --- |
| `FogModeTrips` (DynamoDB) | One item per trip, keyed by `trip_id`, with `alert_sent` |
| `SaveTripFunction` (Function URL) | `POST` actions: `save`, `simulate`, `get`, `check` |
| `CheckConnectionsFunction` | Runs every 5 minutes, scores trips where `alert_sent = false`, and publishes alerts |
| `FogModeAlerts` (SNS) | Emails the address in `AlertEmail` |
| `index.html` | Trip form, local risk preview and live demo controls |

### Risk model

All times are in minutes after midnight.

- `slack = leg2_departure_min - last_eta_min`
- **Patchy data:** the effective update age is `last_update_age_min` plus the minutes since the trip was last updated. Once the age is over 10 minutes, a buffer of `2 + ceil((age - 10) / 2)` minutes is added, up to 15 minutes.
- **Variable platform changes:** the change time is a range from `min_transfer_min` to `max_transfer_min`.
- `HIGH`: slack < best-case change time. The connection is lost even if everything goes well.
- `AT_RISK`: slack < worst-case change time + stale-data buffer.
- `OK`: anything else.
- **Suggested next service:** the first leg 2 departure, stepping by `leg2_headway_min`, that you can still catch after the worst-case change time plus the buffer.

### No alert spam

Before publishing, the checker claims the alert with a conditional DynamoDB update (`SET alert_sent = true IF alert_sent = false`). Overlapping runs can't send the same alert twice. If publishing fails, the claim is released so the next run tries again. The scan reads only trips that haven't been alerted.

## Deploy

```powershell
sam validate --lint
```

```powershell
sam build
```

```powershell
sam deploy --guided
```

Then confirm the SNS subscription email, paste the `SaveTripFunctionUrl` output into `SAVE_TRIP_URL` in `index.html`, and open the file in a browser.

## Demo script

1. Save a trip with an 8–12 minute connection and fresh data. It shows `OK`.
2. Click **Patchy data: last update 25 min ago**. The stale buffer grows and the trip turns `AT_RISK`.
3. Click **Train delayed +5 min** or **+10 min** until the trip turns `HIGH`.
4. Click **Run cloud check now**. One email arrives with the backup service.
5. Click **Run cloud check now** again. No second email is sent, which shows deduplication working.
6. Click **Re-arm alert** to repeat the demo.

## Notes

- The Function URL is public (`AuthType: NONE`) for the demo. Anyone with the URL can create trips or trigger a check.
- Clean up when you're done:

```powershell
sam delete
```

## Run locally (no AWS account): LocalStack + Docker

1. Start Docker Desktop.
2. `powershell -ExecutionPolicy Bypass -File .\deploy-local.ps1`. This starts the open-source LocalStack 4.12 image (the last version that needs no auth token), deploys `fog-mode-console.yaml`, and writes the local Function URL into `index.html`.
3. Open `index.html` in your browser. The 5-minute EventBridge schedule runs inside LocalStack.
4. Alerts are published to the emulated SNS topic. LocalStack doesn't send real email, so show the alert in the page or in `docker logs fogmode-localstack`.
5. Stop with `docker stop fogmode-localstack`. Remove with `docker rm -f fogmode-localstack`; the state is in memory, so the next run redeploys from scratch.
