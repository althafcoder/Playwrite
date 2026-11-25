# New Bot Process Instructions Template

Copy `instructions/_template/` to `instructions/<bot_id>/` and `bots/_template/` to `bots/<bot_id>/`.

## Scope
- Website: `https://portal.example.com/`
- Allowed domains: `portal.example.com`
- Authorized actions: describe read-only navigation and download scope here.

## Process Steps
1. Open `{profile.portal_url}` and log in with `{profile.username}` and `{profile.password}`.
2. If the portal requires OTP/MFA, pause with `wait_for_manual_otp` until the authenticated dashboard indicator is visible.
3. Navigate to the target section and search for `{input.target_record}`.
4. Match the unique row and download the document matching `{input.document_keyword}` into `{input.download_root}`.
