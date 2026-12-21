# Phonos legal review for the operator

This is an engineering review for a German hosted service and independent installations. It is not a legal opinion. The software license remains unchanged.

## Before relying on the notices

1. **Verify the operator and contacts.** The app and preview hostnames use the [published imprint](https://fyreflysystems.de/scientific/impressum/). Check both published service email domains, representation, VAT ID and address against current records. Independent operators need their own disclosures. See [DDG § 5](https://www.gesetze-im-internet.de/ddg/__5.html).
2. **Reconcile the [privacy policy](https://fyreflysystems.de/scientific/privacy/#phonos) with production.** For each processing purpose record the legal basis, required fields, recipients, processors, countries, safeguards and deletion schedule. Verify log rotation, backups, prompts, files and account deletion against the published periods. Obtain evidence for processing agreements and transfer claims. Assess identifiable genetic and health data separately, including the Article 9 condition and whether a DPIA is needed. See [GDPR Articles 5, 6, 9, 13–14, 28, 35 and 44–49](https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng/).
3. **Audit device storage before sign-in.** Check actual browser requests on both domains. Classify CDN cookies, persistent login, language, dismissal flags, local layouts and caches. Gate any non-exempt read or write before it occurs and provide withdrawal where consent is used. See [TDDDG § 25](https://www.gesetze-im-internet.de/ttdsg/__25.html).
4. **Review assent.** Older Google or administrator-created rows can show acceptance without evidence. Preserve them for review. New administrator-created accounts start unconfirmed. New Google sign-ups must affirm the terms. Decide whether to require a separate first-login acceptance screen. Record the presented version, language and timestamp for each future terms revision. Check the [service terms](https://fyreflysystems.de/scientific/terms/#phonos) against eligibility, optional age collection, parental authorization and the tester program. Do not equate terms acceptance with privacy consent.
5. **Have German counsel review liability and distribution.** Review LICENSE section 5 and published downtime exclusions against [BGB § 309 no. 7](https://www.gesetze-im-internet.de/bgb/__309.html) where applicable. A savings clause alone does not resolve an overbroad exclusion. Check that release archives include LICENSE, NOTICE, DISCLAIMER.md, THIRD_PARTY_LICENSES.md and required third-party texts. Check the standalone SDK and each model's code, weight and hosted API terms independently. The commercial restrictions prevent the core from meeting the [OSI definition of open source](https://opensource.org/osd).

Scope covers the v2.0.005 changes based on 3a1be44. This review covers public notices, selected provider terms and account registration. It does not certify the hosted service, its contracts or every package in a built image.

## Independent installations

Review the operator’s own endpoints, agreements and notices. A privately operated NIM endpoint and an NVIDIA-hosted API can have different terms and data recipients. Repository users receive no access to the internal preview. Verify any external processing before describing an installation as local-only.

### Publish operator documents

Use the following optional environment variables with public HTTPS URLs. Keep credentials and temporary links out of these values. The links appear on independent installations only. Without a URL, the page provides guidance and users still need a means of contacting the actual operator.

| Setting | Page | What the operator should supply |
|---|---|---|
| `PHONOS_IMPRINT_URL` | `/impressum` | Legal identity, address, representation, contact and applicable registration or regulatory details |
| `PHONOS_PRIVACY_URL` | `/datenschutz` | Purposes, legal bases, recipients, retention, transfers, data subject rights, complaint route and contact |
| `PHONOS_TERMS_URL` | `/terms-of-service` | Authorized users, service limits, availability, suspension, termination, export and deletion, support and mandatory rights |

### Keep a record of what changed

The registration form links to a local notice in the selected language. A new account can record the notice revision, deployment category and linked language in `user_credentials.tos_notice_id` alongside the acceptance timestamp. Older clients without a revision leave it null. Existing rows are not backfilled. A record cannot establish that someone read a page or agreed to a separate provider agreement.

Archive the actual text and the linked operator documents before changing them. Update `NOTICE_REVISION` in `phonos_app/helpers/legal.py` when the terms materially change. The identifier does not snapshot external URLs. Assess whether a change needs a fresh agreement. Define record access and deletion periods separately from general logs.

### Distribution risks to resolve

The Linux release currently uses a single executable. Check replacement and relinking rights for any included LGPL libraries and retain corresponding source or offers where required. Shipping attribution files alone cannot resolve those obligations. The wheel notices cover the declared files and do not establish completeness for all bundled dependencies.

The core license limits commercial use. The CLI and SDK have separate MIT grants. Avoid presenting a permissive upstream model license as permission for commercial use of Phonos. Review the broad liability exclusion in section 5 under [BGB § 276(3)](https://www.gesetze-im-internet.de/bgb/__276.html), [§ 307](https://www.gesetze-im-internet.de/bgb/__307.html) and the applicable rules for standard terms. In particular, liability for intentional conduct cannot be waived in advance under § 276(3). Obtain legal review before changing the grant or claiming a blanket liability waiver.

## Internal testing at preview.fyreflysystems.de

1. **NVIDIA access.** The preview is for authorized internal testing only. Confirm access controls separately from the notice. Check the actual provider agreement for internal evaluation rights and authorized personnel. Verify MolMIM and GenMol separately. A disclaimer cannot supply permission.
2. **Google access.** Confirm the Gemini tier, jurisdiction, permitted audience and data reuse rules. Verify AlphaGenome eligibility independently. Review AlphaFold 3 organization eligibility, parameter custody and output restrictions. Check a distributed result for the required attribution, notices and modification history. See [the disclaimer](../DISCLAIMER.md).
3. **Privacy and contracts.** Compare the [hosted terms](https://fyreflysystems.de/scientific/terms/#phonos) and [privacy policy](https://fyreflysystems.de/scientific/privacy/#phonos) against the actual provider list, controller details, retention, transfer safeguards, legal bases, user rights and deletion channels. Include Google sign-in, CDNs, proxies, AI gateways and downstream recipients. Have German counsel review these points and the applicable internal testing conditions. Neither external page was accessible during this review.
4. **Acceptance.** Google registration now requires affirmative acceptance. Existing accounts are unchanged. Determine which accounts need prospective acceptance and retain the accepted text and revision with the timestamp. A timestamp alone cannot demonstrate which terms were displayed. Keep optional privacy consent separate from contract acceptance.
5. **Distribution.** Record image digests, lockfile versions and all bundled assets for the release. Match them to [third-party notices](../THIRD_PARTY_LICENSES.md), preserve upstream license texts, and check corresponding-source obligations. Review the Redis server version separately from redis-py. Resolve entries marked “verify” before distributing affected components.

## Walkthrough

Open the registration page, terms, privacy notice and licenses in English and German. Confirm that hosted links lead to the applicable Phonos sections. With a designated test account, check the Google sign-up and existing-user sign-in flows. Compare the providers shown in the account settings with the notices before submitting any content. Record discrepancies without copying credentials or user data.

The retired Metal3D entry and dedicated result scanner were removed. Historical files were not migrated or deleted. Check archived records if those results were previously used. The generic file listing may omit specialized artifacts.
