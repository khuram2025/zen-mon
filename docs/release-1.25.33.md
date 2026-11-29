# ZenPlus 1.25.33

Clearer service categories in Inventory -> Services.

- Windows services that are new in Windows 11 24H2 and Windows Server 2025
  (for example Delivery Optimization, Declared Configuration, Kerberos Local
  Key Distribution Center, GameInput and the Windows AI Fabric service) are
  now listed as Operating system services. They are hidden by default with
  the other operating system services instead of leading the list as Other.
- BitLocker is listed under Security, ASP.NET State Service under Web server,
  RustDesk under Remote access, ZeroTier under Network and the Google Chrome
  elevation service under Updates.
- Your own applications are not guessed and stay under Other.

Categories only label the list: alert rules, counts and existing incidents are
unchanged.

Includes everything in 1.25.32. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved.
Details: PR #219.
