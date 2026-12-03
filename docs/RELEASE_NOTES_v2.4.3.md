# AI Hub v2.4.3

Includes everything released since v2.4.2.

## Sign-in

- **The site's address can open on the sign-in page.** By default, someone who is not signed in and opens the site's address sees the public landing page. With `HOME_REDIRECT_TO_LOGIN=true` in `.env`, they are taken to the sign-in page instead. Signed-in users are not affected: they go to the dashboard or The Agent as before. Logout lands on the sign-in page too, and still ends The Agent in that browser.

  Do this with the setting, not with a redirect rule in the web server in front of AI Hub. A rule there cannot tell who is signed in, so it sends people round in a loop after they sign in.

## Database connection

- **The chosen database driver is checked at start.** The ODBC driver used to be picked from what is installed on the server, not from what connects. Each service now opens one connection with the chosen driver when it starts. If that fails and the other known SQL Server driver connects, that one is used for the run, and a message names both drivers, the reason and the setting that fixes the choice. If neither connects, the message lists the server, the database, the user and each driver's own error.
- **Start-up messages no longer show secrets.** The "Override applied" lines printed at start leave out passwords, keys, tokens and the password inside a connection string.

## Upgrade notes

Run the v2.4.3 installer, restart the AI Hub services and hard-refresh your browser (Ctrl+Shift+R). No database migration is required.

**New optional settings** (none has to be added; each is shown with its default)

| Setting | Default | What it does |
|---|---|---|
| `HOME_REDIRECT_TO_LOGIN` | `false` | `true` = a visitor who is not signed in goes from the site's address straight to the sign-in page |
| `DB_DRIVER_CHECK` | `true` | `false` = do not test the database driver at start |
| `DB_DRIVER_CHECK_TIMEOUT` | `10` | Seconds the driver test waits for a connection |

A change to `.env` takes effect when the AI Hub services are restarted.
