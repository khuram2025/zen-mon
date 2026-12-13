# ZenPlus 1.25.66

## LDAP and Active Directory sign-in

In General Settings → Users → Authentication, choose LDAP / Active Directory. The Connection tab takes the service account DN or UPN and its password. Changing the address, port, TLS settings, directory CA or service identity requires re-entering the bind password. The server enforces this for both tests and saves. A directory that intentionally permits anonymous searches can use two blank service fields and explicit removal of any stored secret.

On Test, leave both test-user fields blank for a single service bind. A full test needs both fields. The administrator sees connection, TLS, service bind, lookup, user verification, role and admission results as applicable. Service rejection stops before user verification. Known AD account status codes receive a plain-language explanation. Unknown results use a generic message. Raw directory diagnostics stay out of test history. Draft results do not mark the saved configuration healthy. A saved test result belongs to one configuration revision.

The standard AD filter accepts a short name or full user principal name. A UPN must resolve to one entry whose short name also uniquely identifies that same object. A mail alias alone is insufficient. Custom filters keep their existing meaning and must include the username placeholder. Use the short account name in exact AD username rules. Check for conflicting local or other-provider accounts before changing mappings.

Listed-only admission continues to require an assigned LDAP account or an exact AD username rule. A group rule alone cannot enroll someone in that mode. Administrators now see a warning when no listed accounts or exact names can admit users. A successful directory test can still show a ZenPlus admission denial. Check that decision separately. Only direct memberships are evaluated.

This signed appliance-only update makes no schema, agent, password, access grant or provisioning-policy changes. Follow the appliance updater rollback procedure if needed.
