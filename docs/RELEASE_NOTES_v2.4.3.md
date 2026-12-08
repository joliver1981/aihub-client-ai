# AI Hub v2.4.3

Includes everything released since v2.4.2.

## Sign-in

- **The site's address opens on the sign-in page.** Someone who is not signed in and opens the site's address is taken to the sign-in page. Before this release they saw the public landing page. Signed-in users are not affected: they go to the dashboard or The Agent as before. Logout lands on the sign-in page too, and still ends The Agent in that browser. To bring the landing page back, set `HOME_REDIRECT_TO_LOGIN=false`.

  Do this with the setting, not with a redirect rule in the web server in front of AI Hub. A rule there cannot tell who is signed in, so it sends people round in a loop after they sign in.

- **Single sign-on happens without the sign-in page.** Where one single sign-on (SAML) provider is switched on, a person who is not signed in is sent straight to it instead of seeing the sign-in page and clicking **Sign in with ...**. Someone the identity provider already knows lands in AI Hub directly; anyone else signs in on the identity provider's page. To go back to the sign-in page with its button, set `SSO_AUTO_SIGN_IN=false`.

  What to know:

  - **Local accounts, including the built-in `admin`:** open `/login?local=1` (for example `https://aihub.yourcompany.com/login?local=1`). That address always shows the sign-in page.
  - **After Logout** the sign-in page stays on screen in that browser until someone signs in again. Otherwise the identity provider, which still knows the person, would sign them straight back in.
  - **If a sign-in does not complete,** the browser is shown the sign-in page, not sent round again.
  - **When it does not apply:** more than one single sign-on provider is switched on (the person has to choose), the provider is not fully set up, or AI Hub is reached over plain http. The sign-in page is shown as before.
  - **Shared computers:** a person who is still signed in to the identity provider in that browser is signed in to AI Hub without being asked. People who share a computer should log out of AI Hub and of the identity provider, or close the browser.
  - Active Directory (LDAP) sign-in uses the password form and is not affected.

## Database connection

- **The chosen database driver is checked at start.** The ODBC driver used to be picked from what is installed on the server, not from what connects. Each service now opens one connection with the chosen driver when it starts. If that fails and the other known SQL Server driver connects, that one is used for the run, and a message names both drivers, the reason and the setting that fixes the choice. If neither connects, the message lists the server, the database, the user and each driver's own error.
- **Start-up messages no longer show secrets.** The "Override applied" lines printed at start leave out passwords, keys, tokens and the password inside a connection string.

## Upgrade notes

Run the v2.4.3 installer, restart the AI Hub services and hard-refresh your browser (Ctrl+Shift+R). No database migration is required.

**Changes in behaviour after the upgrade**

- **The site's address:** signed-out visitors now get the sign-in page instead of the landing page. `HOME_REDIRECT_TO_LOGIN=false` restores the landing page.
- **Installs with single sign-on (SAML) switched on:** signed-out visitors are sent to the identity provider without seeing the sign-in page. Tell whoever uses a local account, the built-in `admin` included, to use `/login?local=1`. `SSO_AUTO_SIGN_IN=false` restores the sign-in page with its button.

**New optional settings** (none has to be added; each is shown with its default)

| Setting | Default | What it does |
|---|---|---|
| `HOME_REDIRECT_TO_LOGIN` | `true` | `false` = a visitor who is not signed in sees the public landing page at the site's address |
| `SSO_AUTO_SIGN_IN` | `true` | `false` = the sign-in page is always shown, with its **Sign in with ...** button |
| `DB_DRIVER_CHECK` | `true` | `false` = do not test the database driver at start |
| `DB_DRIVER_CHECK_TIMEOUT` | `10` | Seconds the driver test waits for a connection |

A change to `.env` takes effect when the AI Hub services are restarted.
