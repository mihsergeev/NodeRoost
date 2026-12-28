# Changelog

[Русская версия](CHANGELOG.ru.md)

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and the
project follows [semantic versioning](https://semver.org/).

## [0.44.6] - 2026-12-29

### Fixed

Joining has been tried on a real macOS for the first time:

- Names with the panel's certificate did not open on Mac, iPhone and iPad, although the certificate installed without errors: Apple systems refuse a root that excludes 1024 domains or more, and ours excludes 1438. They now get their own copy of the same root with a shorter list. Nothing has to be reissued, and nothing changes on other machines.
- On a Mac, run the certificate command from the DNS section once more. On iPhone and iPad, install the certificate from the new "For iPhone, iPad and Mac" button; its fingerprint is different.
- The Mac script asked to install Homebrew when it was already there but not in PATH.
- If the Tailscale app is installed on the Mac, the script says so at once and does not put a second client next to it.
- On Intel Macs the script warns that the installation takes 15-20 minutes: Homebrew no longer ships ready-made builds for them.
- The hint about restarting the service on a Mac named the Linux command.
- The Tailscale client sometimes sends the key twice, mostly after `tailscale down`, and is refused the second time. The script then said that the command had already been used, and the machine was left without a connection although it had joined. It now checks with the server and finishes the job, on Linux and Windows too.
- After a node was deleted in the panel, a repeated old command reported that the machine had joined, although it had no connection. The same happened when the control server did not answer. The script now waits for the connection, up to 15 seconds, and only then reports success, on every system.
- The certificate command left old panel certificates on the Mac if there were several of them.
- A command with a key the network no longer has ended on Linux and macOS with a bare English line and no explanation.

## [0.44.5] - 2026-12-28

### Fixed

The join script was tested on a real Windows 11 machine for the first time:

- A Windows server dropped off the network after a reboot until someone signed in. A machine added or reconnected as a server now stays in the network all the time. On servers that are already connected, run `tailscale set --unattended` as administrator once: the node edit window shows a reminder.
- "Reconnect" and a repeated join command switched off this mode if you had turned it on yourself. It is now kept, for devices too.
- A repeated command downloaded and installed the same version of Tailscale again, and that cut a remote session going through the network. An up-to-date client is now left alone.
- Errors were buried in PowerShell's own output and printed twice. There is now one clear message, including for an expired key, a control server that does not answer, a failed download and a command that is no longer valid.

## [0.44.4] - 2026-12-28

### Fixed

- A join command that had expired, been used or been revoked ended with a bare `curl` error 404. It now says what happened and that nothing was changed on the machine. The agent install command does the same.
- The agent could not be removed with its command after the node had been deleted from the panel. The command now works.
- Installing the agent on a machine where the Tailscale service is stopped ended with an unclear "state not received". It now says so at once and shows the command that starts the service.

## [0.44.3] - 2026-12-27

### Fixed

Adding and reconnecting:

- The "Reconnect" script failed with "flag provided multiple times" if the node had already noticed that its record was deleted. The old record was gone by then, so the node stayed out of the network.
- The name chosen for a machine that was already in the network was applied only while the window was open. The panel now sets it itself within a minute after the machine connects.
- A machine that had left the network and was added again with an invitation silently lost its roles, and access granted to those roles stopped working. The panel now gives the roles back to the same machine.
- A machine added as a device by mistake and then added again with "Add server" stayed a device if the window was closed.
- During the first minute after connecting, a new server could not be given an access rule, and a role given to it made it a device for good.
- Starting "Reconnect" and closing the window made the server vanish from the panel without a trace, and a day later its rules were silently removed. It is now shown at the top of the pages, where you can get a new script or remove the node for good. "Add server" with the same name warns about it.
- After "Reconnect" a server spent up to a minute among devices, without its rules. The settings now move over as soon as the window says it is reconnected.
- Removing the last role turned a server without an explicit type into a device. Roles no longer change the type.
- On a new panel, the first two invitations issued at the same moment failed with error 502.

Join command:

- On a machine with an old Tailscale the command hung without a word. The wait now has a limit, and the script says that the client has to be updated.
- After `tailscale down`, the command with an invalid key reported that the node was connected although it was not.
- In an LXC container without `/dev/net/tun` the script advised starting a service that could not start. It now says what to allow on the host.
- On Alpine a stopped Tailscale service is now started automatically.
- Clear messages instead of raw errors: the key is already used or expired, you are logged in over SSH through the very network being changed, the client comes from snap, the service still runs the old version after the client was updated.

Agent:

- After the agent was removed with the command from the panel, an "agent is silent" alert arrived.
- Removing the agent without root reported success while the agent kept running. The install and remove commands now include `sudo`.
- The agent command pasted on the wrong server installed the agent with the routes of another node. It now stops and says which node it is for.

Panel:

- If the alert channel was set up while headscale was down, only "available again" arrived. The message about the outage now comes first.
- The windows for editing a node, alerts and bulk access closed without asking and lost what was typed. Removing a rule or a route with the cross now asks for confirmation too.
- A window opened from the node card could close by itself when the list refreshed and the node moved to another section.
- When the session ends, the sign-in page says so.
- The log shows the name of a deleted node, not just its number.

Installation and upgrades:

- `ops/install.sh` started from a panel installed outside `/opt/noderoost` set up a second, empty one over the running one. It now works with its own panel, and stops if it finds another one next to it.
- A typo in `NODEROOST_ALLOW_IPS` kept Caddy from starting, and the control server with it. `ops/update.sh` now checks the list before it begins, and the documentation has a command to check it.
- On servers without cron the panel watchdog and the offsite backup did not run, while the installer reported success. Cron is now installed, and there is a warning if it is not running.
- Running `install.sh` again showed the original password even if it had been changed long ago, and dropped your own commits from the directory.
- With your own changes in the directory, `update.sh` prints ready commands to upgrade and put them back.
- `install.sh` warns if a domain does not point to the server yet.

### Changed

- Before "Reconnect" the panel warns that the node drops off the network right away, before the script is run.
- For a server on Windows or macOS the window no longer offers to install the agent: it runs on Linux only.

## [0.44.2] - 2026-12-27

### Fixed

- A server added with "Add server" ended up in Devices if the window was closed before the machine connected. The window itself was saving the type. The panel now remembers it, and the window can be closed right away. For nodes that already landed in the wrong section, set the type to Server in the node card.
- The join command failed on a machine where Tailscale was installed but its service was turned off: `failed to connect to local tailscaled`. Repeating the command did not help. The script now starts the service and enables it at boot, and if the service does not start, it says where to look for the reason.
- "Back online" was not sent if a server that went down was brought back with "Reconnect".
- The warning that access is about to expire was not sent if the alert channel was set up after the moment to warn had come. The same applied to the message about access that cannot be removed.
- If the session ended while editing the DNS section, everything typed was lost. The changes now come back after signing in with the same username. They are kept only in the memory of the browser tab.

### Changed

- The list of invitations shows what is being added: a server or a device.

## [0.44.1] - 2026-12-27

### Fixed

- Alerts waiting to be repeated were lost when the panel restarted, for example during an upgrade. They are now kept in the database, and after a start the panel tries to send them right away. The number of attempts is not reset, and messages older than a day are not sent. The queue is not included in backups: otherwise restoring an archive would send old messages.
- Repeating "Reconnect" for a node that had not come back yet left the previous key working until it expired, up to an hour. A second machine with the roles of that node could join with the first script. The previous key is now deleted as soon as the new one is issued. If Headscale does not delete it, the invitation stays in the list, where it can be revoked.

## [0.44.0] - 2026-12-27

### Added

- An issued invitation can be revoked. The Servers and Devices pages list the invitations nobody has joined with yet: who issued each one, until when it works, whether the script has already been downloaded. "Revoke" deletes the key in Headscale and closes the link, so a downloaded script no longer works either. The same button is in the windows that issue a script. If a machine has already joined with the invitation, the panel says so.
- Retention period of the action log, in "Log and diagnostics". The log used to be kept forever, and the database kept growing. The period is a year by default. It cannot be shorter than 30 days, and shortening it requires the password: otherwise a stolen session could erase its own traces.

### Fixed

- Alerts:
  - With both Telegram and a webhook set up, a message that one of them had accepted and the other had not was never repeated to the other. It is now repeated there separately, up to four times over about five hours.
  - A message about a sign-in lockout, a password change or an issued backup was lost if no channel was available at that moment. It is now repeated too.
- A clock that jumped ahead (a virtual machine waking up with a wrong date) erased the history of the node chart. History is now cleaned up only after the clock has been steady for an hour.
- If reconnecting a node failed because Headscale did not delete its old record, the unused key with the roles of that node kept working for an hour.

### When upgrading

- Log records older than a year are deleted an hour after the upgrade. To keep them, choose another period in "Log and diagnostics" → "Action log" right after upgrading.
- Invitations issued before the upgrade are not in the list. They expire within an hour.

## [0.43.0] - 2026-12-27

### Security

- When the panel database failed in the middle of a query, the backend log got the values of the query too: the CA key, 2FA secrets, agent tokens. They are no longer written. If you had such failures, look for `[parameters:` in old backend logs, and delete or restrict them.
- `ops/restore.sh`: an archive with an impossible file date passed the size limit on unpacking.
- Images are published only from a tag that carries the version of the code and points to a commit in `main`.
- Database image: BusyBox with a fix for CVE-2026-124747.

### Fixed

- Agent, release 24:
  - A server with forced internet access through a gateway did not answer at its public address after a reboot with a full disk, or with a disk that had become read-only.
  - A node with such access, once deleted in the panel, was left without internet. The agent now takes the access off when the network has disconnected the node.
  - An answer of the panel cut short was applied as a complete one.
  - If the clock had been ahead during a failed update, the update was not tried again until that time came.
- Joining a machine whose node had just been deleted in the panel hung, although the node was already on the network.
- Large networks:
  - A direction for all devices made the policy grow past 4 MB, and Headscale stopped accepting any, including the ones that remove expired access. Rules are now merged, and the refusal is explained.
  - An edit that took longer than a minute showed an error although it was applied.
- Restore and update:
  - If `ops/restore.sh` was killed before the end of the import, the next run deleted the previous Headscale database. It is now returned, or kept in `data/headscale/before-restore-<date>`.
  - Ctrl+C after the import left the panel without a working Headscale key. The script now finishes the work.
  - After an interrupted move to a new Postgres, a rollback of `ops/update.sh` could take the wrong database image.
  - The first installation sometimes failed because the database was considered ready too early.
- Alerts: if a channel accepted "offline" but answered too late, "online again" about this node, agent or Headscale never came.
- Changing the address range of the network in the settings no longer removes IPv6 from it.
- "Check access" takes into account that a node serving an address may also be an exit gateway the source is allowed to use, and chooses among several networks the way Headscale does.
- Invalid characters in the login, password, numbers and versions gave a server error instead of an explanation.
- Interface:
  - When the type of an open node changed, the card of another node took its place. The panel now follows the node, and waits if a window with unsaved text is open.
  - A wrong role name in "Edit node" was refused after the other changes had been saved.
  - Leaving with unsaved DNS servers, company name or address range did not ask.
  - DNS: a long address covered the certificate checkbox, and it is now said when nobody can pick up a certificate because the node has no agent.
  - The Routes window explains how to allow a node that offers itself as an exit, and that a device with an approved route becomes a server.
  - The "Android" button did not fit on a phone.
- Your own build: the agent could not be signed with your own key if its script had not changed.

### Changed

- Country table: December 2026.
- The documentation is corrected: manual installation, your own build, network isolation, two-factor sign-in, and Java, which ignores the constraints of the CA root.

### Upgrade notes

- Agents can be updated to release 24 from the node cards.

## [0.42.0] - 2026-12-26

### Fixed

- Agent, release 23:
  - When the gateway a node is forced to use for internet access stopped working, this access could not be taken off from the panel: the node lost DNS along with the internet and could not find the panel. The agent now remembers the addresses of the panel and does without DNS.
  - A server with such access did not answer networks behind a second router, for example an office subnet with a static route through another interface.
  - After a reboot such a server could stay unreachable at its public address for more than a minute.
  - On minimal systems without `cmp` the agent applied the same task every minute, and without `/etc/sysctl.d` it did not enable forwarding.
- Joining a node:
  - A hung Tailscale mirror stopped joining forever. After half a minute without data the script now takes the client from the official site.
  - If the trust store was not updated when a node reconnected, the agent did not repeat it, and the CA root of the panel stayed untrusted.
- If the name of a node was given to another one while the first was reconnecting, and that one was reconnected too, the settings, rules and agent access of the first were lost.
- Large networks:
  - With an exit gateway and hundreds of nodes, Headscale takes more than 10 seconds to accept a policy. The panel took it for a refusal and rolled the edit back; it now waits up to 25 seconds.
  - Checking connections and building the policy take about half the CPU time.
- Alerts:
  - The host watchdog kept silent if the root file system became read-only after a disk failure.
  - A repeated alert now starts with a mark that it is a repeat: "offline" repeated after "online again" read as a new outage.
  - "The agent is silent" and a failed backup were lost if no channel was set up at that moment or the panel was stopped while sending.
  - With metrics collection off, messages about silent agents did not come.
  - A clock set back was taken for the return of an agent.
  - Two windows saved at the same time could replace each other's settings.
  - If the answer to saving was lost, the next edit was refused as "changed in another window".
- Restore:
  - A disk that filled up during `ops/restore.sh` left Headscale with an empty key, and it did not start again. Free space is checked first, and returning the previous files no longer needs any.
  - Restoring with the panel database stopped failed with an unclear error. The script now starts it.
  - Marks "this failure has been reported" came from the archive with the settings, and the next such failure passed silently.
- `ops/restore.sh` and `ops/update.sh`: Ctrl+C with the output piped to `tee` sometimes did not stop the work although the prompt was back.
- `ops/update.sh`: if moving to a new Postgres version failed for lack of disk space, the script said that the previous version of the panel was running while it was stopped.
- `ops/backup-offsite.sh`: an interrupted upload went on and sent a false alarm.
- `ops/install.sh`: an installation interrupted while writing `.env` no longer leaves it incomplete.
- "Check access": the "internet" rule is evaluated the way Headscale does it, and if several nodes serve a network and one of them a more specific one, the node that will carry the traffic is named.
- Devices allowed to use a gateway right after they reconnected lost this permission.
- DNS: the warning about nodes that cannot reach the target of a name skipped nodes where "DNS from the mesh" had once been switched off. This setting is long gone, and the hints no longer advise changing it.
- Interface:
  - The "Download" button in the Backups window did not fit and was cut off.
  - The node card and the Access page said "all denied" although a direction from Routing grants access to an external address. Directions are now shown there too.
  - Following a link to a node dropped unsaved DNS names without asking.
  - Text typed in the "Edit node" window while it was being saved was lost. The fields are now disabled for that time.
  - The reasons of a failed alert or backup check were not translated into English.
  - A long role stuck out of the "Edit node" window.

### Changed

- The DNS section of the installation guide describes the current behaviour.
- python-dotenv 1.2.5.

### Upgrade notes

- Agents can be updated to release 23 from the node cards.

## [0.41.0] - 2026-12-26

### Security

- A CA switched off in the panel stayed trusted on a node if updating its trust store failed once (a full disk, a restart). The agent now repeats it until it succeeds.
- Routes of the agent removed in one window came back when an older window was saved. Only what was changed in this window is applied, as for approvals since 0.40.0.
- The frontend image has 22 Alpine packages instead of 65: curl and unused nginx modules are gone.

### Fixed

- Alerts:
  - An alert was lost if a channel did not answer for three minutes, for example a Bot API mirror with Telegram down behind it (a regression of 0.40.0). It is now repeated ever more rarely, up to four more times, until the channel answers.
  - After a database outage longer than the delay the panel reported that agents were silent, although they were working.
  - "Back to normal" about an agent or a backup did not come if the panel was restarted in between.
  - The warning about an expiring node key was lost if channels were set up later than it was due.
  - An older alerts window replaced the token changed in another one. The same for DNS settings. The panel now refuses and shows or asks to open the new ones.
  - The host watchdog kept silent when the disk was completely full.
- Restore:
  - A connection lost during `ops/restore.sh` could leave new panel settings with the old Headscale database, or hang the restore. It now works apart from the terminal, as the update does.
  - On a server with another address the nodes lost the relay (DERP), and nothing said so. The script prints the command that fixes the address and the name.
- A role given to a server within a minute after it reconnected turned the server into a device: access rules to it stopped working, and an exit gateway stopped being one. Its type, rules and routes are now moved before the edit.
- "Reconnect" stopped the node's own agent if the control server had been renamed (a regression of 0.40.0).
- Agent, release 22:
  - A node whose internet access goes through a gateway could not become a gateway itself: the task failed every minute.
  - With such access, connections from outside to the public address of RHEL, AlmaLinux and Rocky servers and to ports published by Docker did not work.
  - A node that serves networks lost IPv6 received from the router automatically. Nodes that have already lost it get it back.
  - The agent does not run while the machine moves to another network. It could announce the old routes in the new network. After the move back it is started again, and traces of another panel's agent are removed.
  - An update ordered while the node was off installs the current release even if the panel was updated meanwhile.
  - An agent installed again tells the panel its release at once.
- Backups work when `data/backups` is a separate disk, and killed backups leave no copies of the database in the container.
- `ops/update.sh`: if the disk filled up while the code was being updated, the next run refused because of changes nobody made. The directory is now returned to the previous version.
- `ops/install.sh`: Ctrl+C stops it, and an installation interrupted while fetching the code can be repeated.
- "Check access" said "outside the mesh" about a public network that a node serves when the source had the "internet" rule, and named the wrong node if two nodes serve the same network.
- Interface:
  - A server card shows access from shared rules ("all devices", roles, "any"), not only personal ones.
  - An error of reissuing the agent token was not shown.
  - Leaving the DNS page with unsaved names asks first, and an answer of the server that comes late does not replace names being edited.
  - The node card shows by itself that the ordered agent update is installed.
  - If the list of trusted devices could not be loaded, the 2FA window says so instead of "none yet".

### Changed

- "Test" in the alert settings is now called "Save and test": it has always saved them.
- FastAPI 0.168.5.

### Upgrade notes

- Agents can be updated to release 22 from the node cards.

## [0.40.0] - 2026-12-25

### Security

- Access revoked in one window came back when an older window was saved: exit through a gateway and approved routes were stored as a whole list. The server now applies only what was changed in this window.
- `ops/install.sh`, run again as root, followed links in the data directory that the backend can write to. A compromised backend could have a file outside of it overwritten.
- The API key that the panel itself uses could be expired by its prefix with extra characters, and the panel lost Headscale.
- The size and content limits of `ops/restore.sh` hold for specially crafted archives too.
- A compromised node can no longer fill the memory of the panel with reports about its connections.

### Fixed

- DNS records: after "Allow access" on this page, saving could silently undo names changed in another window (a regression of 0.39.0). A row with an address but no name is reported instead of being dropped.
- A public DNS name of a node that was deleted past the panel stopped resolving on all nodes if no global DNS servers are set. Its route is now removed as after a deletion in the panel.
- "Check access" said "blocked" for a node in the same local network when the node serving that network was offline (a regression of 0.39.0).
- The first request after a restart of the database got 500.
- Alerts:
  - A channel that takes a message but answers after the timeout got "offline" every minute and never got "back online". Now it is repeated at most three times.
  - A changed server clock raises no false alerts about agents and does not delay an alert about a server.
  - A broken `offsite.env`, or one with wrong permissions, raises an alert. The offsite backup used to stop silently.
- Agent, release 21:
  - A node on which the rules for forced exit could not be set was shown as outdated forever. The agent now reports its release separately from the task.
  - If `iptables` was installed after Tailscale, the agent added one more rule every minute and gave wrong advice. It no longer adds them and asks to reboot the server.
  - Taking away the router role, or the agent itself, no longer turns off forwarding that an administrator, WireGuard, virtual machines or containers need.
  - After the panel is restored from an older archive, the agent reports its release again.
  - The CA certificate is installed on openSUSE and Arch too.
  - The installer explains at once that systemd is required, and warns if there is no `openssl`.
  - Removing the agent leaves no broken certificate links and no failed unit.
- Joining a node: an agent of another panel is stopped. It used to announce its routes in the new network a minute later. A missing `tar` gets an explanation.
- Interface:
  - The menu fits screens up to 1100 px wide.
  - If the answer to issuing a CA root is lost, the page shows the new fingerprint instead of the old one.
  - A loading error no longer looks like an empty list.
  - Expired API keys are marked and have no "Revoke" button.
  - "Update agents" shows that the update is ordered. It could be pressed again and again.
  - A direction whose network is already served by another node says so instead of "applying…" forever.
  - The rest of the log details are translated into English.

### Added

- An alert 60 days before the end of the CA root, and a mark in the DNS section. On that day all internal names stop opening at once.
- A tab that was open during an update of the panel offers to reload.
- The window for adding a server warns not to close it before the node connects: otherwise the node ends up in Devices.

### Changed

- Headscale logs in the panel leave out successful requests of the panel itself. With many nodes they pushed out everything else.
- flag-icons 7.10.0.

### Upgrade notes

- Agents can be updated to release 21 from the node cards.
- If a public name does not resolve on the nodes and its node was deleted before 0.39.0, look for it in `dns.nameservers.split` in `data/headscale/config/config.yaml` and delete the line. The panel cannot tell it from one added by hand.

## [0.39.0] - 2026-12-25

**If the panel was installed with `ops/install.sh`, the update may stop with `fatal: refusing to merge unrelated histories`.** Run this once and update again (use your own directory if it is not `/opt/noderoost`):

```bash
sudo git -C /opt/noderoost fetch --unshallow --tags origin
sudo /opt/noderoost/ops/update.sh
```

### Fixed

- Panels installed with `ops/install.sh` could not update: the installer fetched a truncated Git history, in which a new release has no connection to the installed one. The installer now fetches all of it, and `ops/update.sh` repairs a truncated one.
- A rule from "Anyone" took the local network away from servers. Headscale counted every announced subnet as "anyone" and gave its route to each target of the rule, so a server in the same network sent traffic for its neighbours into the tunnel, where it was dropped. "Anyone" now means the addresses of the mesh. Such rules never gave extra access.
- A clean installation failed with a umask of 027 or 077 (a common hardening rule): the database could not enter its directory. Running the installer again fixes an installation that stopped there.
- Agent, release 20:
  - On systems with SELinux (AlmaLinux, Rocky, RHEL, Fedora) the agent worked once during the installation and never again, while the installer reported success. The DNS and log helpers of the panel had the same problem.
  - Forced exit is not turned on when the rules that keep the server reachable cannot be set, for example without `iptables`. The server used to stop answering on its public address while the panel showed "applied".
  - After a reboot the server answers on its public address even if the panel is down. The rules used to wait for the panel.
  - A report lost while the panel was restarting is sent again. The node looked outdated until the next change.
  - A certificate can be read by the web server under SELinux, and a key left empty by a full disk no longer blocks the certificate forever.
  - The size limit for answers of the panel works with older curl too.
- Joining a node:
  - Windows PowerShell 5.1: any warning of the client broke the script, moving from another control server did not work, and downloading the installer took minutes.
  - Windows: a newer Tailscale is kept instead of failing with code 1603, and 32-bit PowerShell picks the right installer.
  - macOS: Homebrew runs as the user who started `sudo`, it refuses to work as root.
  - Linux: 32-bit x86, ARMv6 and RISC-V get their own client. An unknown processor gets an explanation instead of the amd64 build.
  - If the name is taken, the script says so. It used to claim that the machine had been in the network before.
  - A failed installation of the CA certificate is no longer reported as done.
- Deleting a node that had DNS names left their routes in the Headscale config forever, and a public name stopped resolving on all nodes.
- A new CA root and the removal of certificates signed by the old one are saved together. A failure in between left the old certificates "valid" until they expired.
- Deleting the last node while Headscale was not answering no longer ends in an endless alert about a lost Headscale database.
- A rule that Headscale would refuse is refused at once, even if it affects nobody yet. Such a rule could be saved through the API and later stopped the whole policy, including the removal of expired access. Roles must start with a letter.
- "Check access" follows the rules when another node serves the network and this one only offers it.
- The list of DNS names can be edited while one of the nodes in it is reconnecting or has disappeared from Headscale.
- An alert about an offline server is not lost if the panel is stopped while sending it.
- A short restart of the database no longer raises "backup NOT created".
- Broken request bodies get 422 instead of 500 with a traceback in the log, including the sign-in page.
- Routes of a node can be saved when it has a route of a direction that it does not announce yet.
- While the database is unreachable, requests fail in 10 seconds instead of a minute.
- Headscale logs in the panel stopped working until a reboot after several quick requests.
- `ops/update.sh`: after an update was killed, it is taken for a working one only if all its services are up, not just the backend. A repeated run keeps the new database image.
- Installer: running it again with the two names swapped, with an IPv6 address next to IPv4 and after an interrupted run gives a correct Headscale config.
- `ops/backup-offsite.sh`: a missing repository, such as a storage volume that is not mounted, raises an alert. A new empty one silently took its place before. The reason of a failure is shown, and cleaning on the storage side no longer causes a false alert.
- The watchdog notices when the server clock has been set back, and only root can hold its lock.
- Interface:
  - With more than 500 ports in all rules together access could be neither changed nor removed.
  - DNS names that were typed but not saved survive a change made in another window or a lost answer.
  - Long names no longer break the access cards, and pages fit a 320 px screen.
  - Dates follow the language of the interface, and log details and field errors are translated into English.
  - Checkboxes show the keyboard focus, "Saved" and old errors disappear in time, and a key created without an answer shows up in the list.

### Changed

- The mask of an address in a rule is stored in one form: `10.0.0.5/255.255.255.0` becomes `10.0.0.0/24`, `8.8.8.8/32` becomes `8.8.8.8`.
- Documentation: how to restore from an offsite backup on a new server, why to keep its password elsewhere, and how to edit the Headscale config by hand.

### Upgrade notes

- Agents can be updated to release 20 from the node cards. On systems with SELinux the agent does not poll the panel, so install it again there with the command from the card.
- Forced exit needs `iptables` on the node. Release 20 does not turn it on without `iptables`.

## [0.38.0] - 2026-12-24

### Security

- The management API of Headscale stays hidden for encoded paths too. A path like `/api/v1/..%2fnode` got past the 404 on both proxies and reached Headscale. Without an API key it answered 401 anyway. The whole `/api` is closed now, not only `/api/v1`.
- Scripts for `curl … | sh` run only when they have arrived in full. If the connection broke in the middle of a line, the shell ran what it had: a cut removal script could turn `rm -rf /lib65/noderoost-agent` into `rm -rf /lib`. This covers joining a node, installing and removing the agent, the CA certificate and `ops/install.sh`.
- The one-time key no longer appears in the arguments of `tailscale up` on Linux and macOS, where any local user could see it with `ps`.
- Agent and join tokens no longer reach the web server log on unusual paths such as `//agent/…`.
- `.env` is closed to other users of the server during an update. After a manual installation it could be world-readable.
- Settings that wait for a reconnected node no longer go to another machine when the Headscale database has been created anew and its key numbers have started over.

- The lock files of the update and of the DNS helper are open to root only. Any local user could hold them and block both.

### Fixed

- `ops/restore.sh` started from a terminal stopped the panel and Headscale and hung, or gave up after two minutes: the check of the Headscale config waited for the terminal. This has been broken since 0.28.0. `ops/hs-apply.sh` started by hand had the same problem.
- A lost connection during `ssh host 'sudo ops/restore.sh …'` without a terminal left the panel and Headscale stopped.
- `ops/update.sh` without a terminal (`ssh host 'sudo ops/update.sh'`) no longer depends on the connection either. If it was lost and the new version was broken, the rollback stopped at its first step and the panel stayed down.
- An update that stops before it touches `.env` puts the code and the database image back. Before, DNS changes from the panel were not applied until the next successful update, and on the way from 0.30 or older `docker compose up -d` could leave the panel without its database.
- After `kill -9` or a reboot in the middle of an update, a repeated `ops/update.sh` returns the version it started from if the new one does not work. It used to offer the broken one.
- The rollback works when a migration of the new version is still running in the database, when `.env` has quotes or Windows line endings around the version, and when Docker has already removed the previous database image. If there will be no automatic rollback, the update says so in advance.
- The panel is protected from an installation, an update and a restore running at the same time, also when its directory is opened through a symlink.
- When the disk is full, the update says so instead of ending in the middle of a word. Unfinished database dumps are removed.
- DNS changes were not applied for hours after the server clock had been set back.
- "Reconnect" can be repeated when the answer was lost. The node had already been removed from Headscale, there was no script, and the settings of the node never came back. A second reconnection right after the first keeps the settings as well.
- When most of the network vanishes from Headscale at once, the panel holds the settings even if only a few nodes had any. It used to count only those nodes and erased the settings after five minutes.
- An exit gateway whose tag was lost because Headscale failed in the middle of a change gets the tag back. Devices behind it had no internet while the panel showed the gateway as on.
- An agent that had stopped was reported as working again when its node went offline and came back.
- Keys that are about to expire are reported in one message. A channel that did not respond used to delay every check of the network by seconds per node.
- With more than 2000 connections on a server, the log did not say that a connection could not be cut.
- A route that a direction asked for and that was ticked by hand is withdrawn together with the direction.
- Reconnecting the only node in the network no longer looks like a lost Headscale database.
- The log says what was changed on the node's card.
- Installer: running it again with other names changes the panel address in alerts, `server_url` in Headscale and, with `--public-ip`, the DERP address. The old name of the control server keeps working, so joined nodes do not lose it. An IPv6 address goes to the right field of the Headscale config.
- `compose.tls.yml` ignored `NODEROOST_DOMAIN_ALIASES` and `NODEROOST_HS_DOMAIN_ALIASES`.
- If the installation of the Tailscale client is interrupted, running the same command again repairs it.
- With `compose.caddy.yml` nodes dropped off in a circle after about 250 connections per CPU core: nginx had a limit of 1024.
- After Ctrl+C at the very end of a rollback `ops/update.sh` returned the wrong exit code.
- Interface:
  - The access and term windows close only after saving. A cancelled password or a refusal no longer loses the input.
  - A cut or damaged answer no longer passes for success: lists do not empty and windows do not close.
  - A port list such as `22,80` in the access windows is handled port by port, so the new term covers all of them.
  - Terms are counted by the server clock, not by the clock of the device.
  - Signing out in one tab signs out the others, and roles and directions changed in two tabs do not overwrite each other or double.
  - Windows cannot be closed while they are saving, and "Saved" disappears after the next edit.
  - The window with the join script says when the key has expired and offers a new one.
  - The light theme and print are readable, the pages fit a 320 px screen, and controls have names for screen readers.

### Changed

- The interface files are sent compressed: the main one shrank from 600 to 210 KB.
- The bundled Caddy no longer offers HTTP/3: its UDP port was never published.
- vite 8.4.6, pygments 2.21.1.

### Upgrade notes

- The agent does not change, its release stays 19.
- API: `POST /api/nodes/{id}/tags` accepts `base`, the roles the client has seen. With it only the difference is applied. Without it the list is replaced as before.

## [0.37.0] - 2026-12-24

### Security

- A node could be renamed without the password and without a log entry: the enrollment status request took the new name from its address, so a stolen session could give a server's name to another machine. The name now comes only from the enrollment itself, once and while the key is alive, and the rename is logged.
- After a backup with another CA root was restored, nodes kept getting certificates signed by the previous one. Such certificates are removed and the panel issues new ones.
- Headscale 0.29.9: built with Go 1.27.5 and newer dependencies that carry security fixes.

### Fixed

- An update started from a terminal no longer depends on SSH. It runs as a separate process, finishes on its own after a lost connection and writes its progress to `data/pre-update/update.log`. On Ubuntu 26.04 (sudo-rs) a lost connection used to leave the panel down: neither the update nor the rollback finished.
- Ctrl+C or a lost SSH connection while the database was being moved to a new Postgres version, or while a backup was being restored, left the panel and Headscale stopped. Everything is now put back as it was.
- Two updates at once, or a restore next to an update, are no longer possible: the second one says right away that the first is still going.
- `ops/install.sh` never ran the official Docker installer, and on Debian without Docker the installation failed.
- When git cannot check the directory, the update shows its error instead of talking about uncommitted changes.
- Alerts that no channel accepted are sent again: about the end of a node key, a failed backup, a node or an agent that is back. An agent is no longer called silent right after its node has returned to the network.
- An agent interrupted in the middle of a run could take the routes and the internet exit off the node and never bring them back. A reconnected node could lose them for the same reason: the agent took its task for one already applied.
- The agent called a connection failure or a missing `openssl` a forged update signature.
- Removing the agent turns off the forced exit through a gateway first: otherwise the server could become unreachable by its public address.
- With many connections the agent showed the panel only the first 2000. All of them are now checked in turn, and a long list of cuts in the log is no longer shortened silently.
- Removing the last role or subnet turned a server without an explicit type into a device, and the access rules to it silently stopped working. The panel now warns about it, and a reconnected server stays a server.
- A rule that has stopped working no longer prevents another access from being revoked.
- Saving the checkboxes in the routes window erased a route that had just been given to the agent.
- Names inside the network changed in two tabs no longer overwrite each other: the second tab gets a refusal and a fresh list. API: the `revision` field in `/api/hs-info/dns-records`; without it nothing is checked.
- Adding a node under a name that is taken no longer hangs: the node keeps its own name and the window says so.
- "Check access" said "does not get through" about a public address that the node reaches on its own, past the network.
- Settings of a node whose reconnection was started and abandoned are no longer kept forever.
- With fifty or more agents polling at once the panel could freeze for 30 seconds: requests waited for each other while holding database connections. Checking open connections takes several times less CPU in large networks.
- When Headscale came up with another or an empty database, the panel at once erased the gateway choice and the forced exit of devices, and their traffic went out directly. These settings now wait for the administrator's decision like the others.
- The panel sends an alert about an empty node list in Headscale. It used to stop watching the nodes silently.
- After the clock was set back, an agent could be taken for a live one for hours even if it was silent.
- The panel said nothing about a second failure to remove an expired access if the first rule had been removed by hand.
- A name longer than 64 characters is refused at once if it needs a certificate. The order used to fail every minute.
- Interface: the port in the access windows no longer stays "any" after the target changes, the reconnect window does not close while the one-time script is being prepared, the term window says when the access is already gone, the directions table and the DNS page fit on a phone, and focus returns to the button that opened a window.

### Upgrade notes

- The agent fixes need agent release 19: the "Update the agent" button on the node's card, or the one for all nodes. Until then everything works as before.
- The Headscale version changes, so it stops for a moment while its database is copied. Connected nodes keep talking to each other. The schema of the Headscale database does not change. Rebuild your own image from `NODEROOST_HEADSCALE_IMAGE` yourself.
- This update is started by the previous script, but the new one takes over right after the code is fetched, so the protection from a lost SSH connection already works now.
- The agent sees connections to the server's address in the mesh. If the server advertises a subnet and a client came in by the server's address in that subnet, the connection lives until it is closed, even after the access is revoked.

## [0.36.0] - 2026-12-22

### Added

- Access that has ended or was revoked now closes connections that are already open. Tailscale checks rules only when a connection starts, so an SSH session could outlive the access while the two nodes still saw each other through another rule. Once a minute the agent on the server tells the panel who is connected to it from the network, the panel answers which of these connections no rule allows, and the agent cuts them. Each cut is written to the log, and so is a connection that did not give in.
- When you set a term, the window names the servers where open connections will stay because the agent is missing or old.

### Fixed

- Two runs of the agent on one node no longer overlap. Right after an installation the timer started a second run next to the first, and both changed the routes and the saved state at the same time.

### Upgrade notes

- Cutting needs agent release 18: the "Update the agent" button on the node's card, or the one for all nodes. Until then everything works as before.
- After the agent update, connections that no rule allows any more are cut within a minute, including those that have been open since before the update.
- The agent cuts connections to programs on the server itself. Connections to containers with a published port and to machines behind a node stay open until they are closed: Tailscale hides the client's address from them. The node needs `ss` (iproute2) and a kernel with `CONFIG_INET_DIAG_DESTROY`, which Debian and Ubuntu have.
- The agent sends only the address and the port of a connection. The panel does not store the list.

## [0.35.0] - 2026-12-22

### Added

- Access for a while: a rule can have an end date (from an hour to any date). When it passes, the panel removes the rule from the network and from the list and writes it to the log. An alert comes a day before the end; access granted for a day or less does not send one. If headscale does not take the policy and the access cannot be removed for 10 minutes, an alert says so. A rule whose term has passed is never put into the policy, even if the list of rules comes from an old backup.
- A note at a rule, up to 200 characters: who it is for and why. The panel also keeps the date when a rule was granted. Rules created before this version have no date.
- "Check access" on the Access page and in the node card: whether one node gets through to another node or to an address behind a node, on a given port, by which rule, and if not, why (no rule, the port is closed, a node is offline, the target is a device, the route is not approved). It uses the same rules the panel sends to headscale. API: `POST /api/policy/check`.
- The log says which rules were granted, changed and revoked. Before, it only had their number.

### Changed

- Changing a note or making a term shorter does not ask for the password. A new rule, a longer term and removing the term do.
- Splitting or merging the ports of a rule without adding any no longer asks for the password.

### Upgrade notes

- Rules that exist now stay without an end date.
- `PUT /api/policy/rules` keeps the term and the note of a rule if the request does not have these fields; if several old rules match, the earliest term is taken. Send an empty string to clear them.
- After rules have been saved in 0.35.0, the Access page of 0.34.0 does not open them. To go back to 0.34.0, restore the backup made before the update.
- When access ends, new connections are closed. A TCP connection that is already open can live on while the two nodes still see each other through another rule: Tailscale checks rules when a connection starts.

## [0.34.0] - 2026-12-22

### Added

- `ops/update.sh` puts the previous version back on its own when the new one does not come up: the code, `.env`, the database image, the panel database from the dump if a migration changed it, and the headscale database if its version changed. It checks the panel and every service that ran before, names the reason and exits with code 1. An update cut off by Ctrl+C or a lost SSH connection is rolled back too. `NODEROOST_UPDATE_NO_ROLLBACK=1` keeps the new version for troubleshooting.
- The reconnect window shows one command, like adding a node does. A pasted script goes on after an error, and by then the old record of the node is already gone.

### Fixed

- In the last month of the CA root's life the nodes reissued their certificates and reloaded the services every minute. A certificate that already lasts as long as the root is no longer renewed until the root is reissued.
- "The control server is available again" was lost when the panel restarted while headscale was down, and the outage was reported a second time. The recovery message is also repeated if no channel accepted it.
- A new node cannot take a name that a DNS record of the panel already uses, and the base domain cannot be changed so that a node and a record get the same name. If a node joined with such a name on its own, the DNS page says so, and other names can still be edited.
- A rule for a node that no longer exists is refused. Before, it was saved and gave no access.
- Roles saved in old rules with capital letters work again: headscale keeps tags in lower case only.
- Actions on a node that is gone answer "Node not found" instead of "502 headscale 404".
- The English interface shows server refusals in English. Before, most of them came in Russian.
- The login and password of a proxy in the Bot API address are not sent back to the browser.
- "Add a name" on the DNS page waits until the list has loaded. A name typed in earlier was wiped by the loaded list.
- An interrupted write no longer leaves a cut-off alert script or systemd unit on the host.

### Changed

- The host helpers are updated after the new version has been checked. If that fails, the panel stays on the new version and the script asks to run it again.
- The versions of the test tools in CI are pinned with hashes.

## [0.33.0] - 2026-12-22

### Security

- Changing the DNS settings (servers, MagicDNS, base domain, override on the nodes) needs the current password, and the 2FA code when 2FA is on. A stolen session token alone can no longer send the nodes' DNS queries to someone else's server.
- A new name inside the network, a new target or certificate for a name, and switching a name on need the password too. So does renaming a node, because that name leads to it in MagicDNS. Switching off, removing and reordering names do not.
- Reissuing the CA root and turning on its automatic installation on the nodes need the password.
- Any change to the alert settings needs the password, and so does muting or hiding a node, which stops the alerts about it. "Test" does not ask while the settings are unchanged.
- The agent token of a node is no longer sent with its card. The install and remove commands, which contain the token, are shown after the password; issuing a new token needs it as well, and showing a command leaves an entry in the audit log.

### Added

- Nodes that vanished from headscale all at once are listed on the node pages, and their settings can be removed there, one by one or together. Before, the panel kept them with no way to clear them in the interface. If headscale rejects the change, the settings come back.

### Fixed

- The DNS page and the summary show MagicDNS and the resolver override as on when `config.yaml` does not mention them: this is how headscale reads it. Before, they were shown as off.

### Changed

- API: `PUT /api/hs-info/dns`, `/api/hs-info/dns-records`, `/api/ca` and `/api/alerts` and `POST /api/agent/{id}/reissue`, `/api/nodes/{id}/rename` and `/api/nodes/{id}/meta` answer `400 stepup_required` in the cases above. Send `password` and `otp` in the body or a token from `POST /api/auth/step-up` in `X-Noderoost-Elevation`.
- API: `token`, `setup_oneline` and `remove_oneline` are empty in `GET` and `PUT /api/agent/{id}`; get them from the new `POST /api/agent/{id}/setup`. `GET` no longer creates a token.
- API: `GET /api/nodes/gone` lists the vanished nodes whose settings are kept, `POST /api/nodes/gone/forget` removes the settings.

## [0.32.0] - 2026-12-22

### Security

- Actions that widen access now need the current password, and the 2FA code when 2FA is on: adding or reconnecting a node, a new or changed access rule, the admin flag, a new role, turning a device into a server, exit gateways with their clients and forced exit, routing directions, newly approved routes and exit nodes. A stolen session token alone no longer lets anyone bring a machine into the network or widen access. Removing access does not ask.
- One confirmation lasts five minutes in the tab that made it. It is kept in memory only, is tied to that session and ends with sign-out and with a password or 2FA change. Backups, API keys, password and 2FA changes still ask every time.
- Turning 2FA on or off ends every other session of the account.
- "Check addresses" accepts a routing domain that moved from a public to an internal address only after the password, and always warns about it, even while a confirmation is active.
- If headscale gives a node id to another machine (its database was recreated or restored from an old copy), the new machine no longer gets the rules, admin flag, gateway, directions, routes and names of the previous one. The panel marks such a node and refuses edits of its access until you accept the machine in its card ("Accept all" when there are several). Accepting removes the settings of the previous machine and revokes the routes the panel approved for it.
- In-network names and the MagicDNS base domain can no longer take over a public suffix such as `co.uk` or a reverse zone. Names saved earlier stay in the list without a DNS route, and the DNS page points them out.
- Agent 17: with a forced exit node, a node keeps answering on its public IPv6 address. Before, only IPv4 replies stayed out of the tunnel. Update the agents from the node card.

### Fixed

- Rules, notes, directions, agent settings and names of a node deleted directly in headscale are removed after five minutes, with an audit entry. If many live nodes disappear at once, nothing is removed and the audit log says so.
- Rules for a node, "all servers", admin access and exit through allowed gateways also cover the node's IPv6 address inside the network. Before, on installations with an IPv6 prefix, they worked over IPv4 only.
- A slow headscale no longer stalls agent polls and other edits: the panel saves the change first and pushes it afterwards. If headscale refuses, does not answer or the request is cancelled, the panel puts the change back.

### Changed

- The panel supports the new headscale API v0 next to `/api/v1`, which headscale 0.33 removes. It switches by itself when `/api/v1` is gone; `NODEROOST_HEADSCALE_API` (`auto`, `v1`, `v0`) overrides this.
- API: the requests above answer `400 stepup_required` when they widen access. Send `password` and `otp` in the body, or get a token from `POST /api/auth/step-up` and send it in `X-Noderoost-Elevation`.
- API: `POST /api/auth/2fa/enable` and `/disable` return a new `access_token`; the one used for the request stops working.

## [0.31.0] - 2026-12-22

### Changed

- The panel database moves to PostgreSQL 19.0 (Alpine 3.25). The Postgres image keeps the cluster in `data/postgres/<major>/docker` and refuses to start next to a cluster of an older major, so `ops/update.sh` now moves the data itself: it stops the backend, dumps the PostgreSQL 18 cluster into `data/pre-update`, restores it into a new cluster created in a staging directory, compares the row count of every table and the schema revision, and only then switches to the new cluster. The old cluster in `data/postgres/18` is left untouched as the way back; remove it once the panel works (`sudo rm -rf data/postgres/18`). The move needs free disk space of about twice the database plus 256 MB and stops before `.env` is changed if there is not enough. If anything fails, the update stops, the staging cluster is removed and the panel keeps running on PostgreSQL 18. A plain `git pull && docker compose up -d` does not move the data: the database container will not start, run `sudo ops/update.sh`.

## [0.30.0] - 2026-12-21

### Security

- The password and 2FA code asked before sensitive actions (backup download, API key, password change, 2FA settings) are now also limited per account, not only per source address. With a stolen session token, guesses from many addresses or a whole IPv6 prefix used to get a fresh limit each. A lockout is recorded in the audit log and sends a security alert.
- Downloading a backup, creating a Headscale API key and turning 2FA off send a security alert, like a password change already did.
- Giving a role to a node whose type was detected automatically as a device no longer turns it into a server. Before, such a node silently became a target of "all servers" rules and admin devices got full access to it. The panel now keeps it a device; a server is made by choosing the type explicitly. `PUT /api/nodes/{id}/tags` behaves the same way.
- Node agent release 16. With a forced exit node, the agent keeps the panel's address in the main routing table (`ip rule`, priority 5190): if the exit node died, the agent used to lose the panel and the exit could not be lifted from the panel. The agent no longer installs a certificate issued for another key, and a hung run is stopped after 5 minutes (`TimeoutStartSec`, `timeout 60` around `tailscale set`). Update agents from the node card.
- `ops/restore.sh` checks member sizes and free space before extracting and refuses an archive from a newer panel version without `--force`. A `backup` setting from an archive is validated, so a doctored `keep` can no longer delete all local backups.
- nginx no longer follows symlinks under `/pkgs/`, does not buffer backup downloads to disk, and the CSP has `form-action 'self'`. `Cache-Control: no-store` now also covers `/join/`, `/agent/` and `/ca/`.
- Caddy in `compose.tls.yml` runs with `no-new-privileges` and only the `NET_BIND_SERVICE` capability.
- `100.100.100.100` (the node's own Tailscale resolver) is refused as a global DNS server: with DNS override on nodes it made a resolution loop.
- An empty node list from Headscale no longer pushes a policy without nodes when the panel has rules or settings for nodes.

### Fixed

- A 2FA code typed in groups ("123 456") is accepted. A code that was just used gets its own message and is not counted as a failed attempt.
- Switching a server to a device is refused while access rules point at it: the rules stopped working without a word.
- Renaming a node to a name taken by a panel DNS record is refused.
- A role in an access rule is stored in lower case, so "Web" matches the role `web`.
- Node agents behind one NAT no longer share one request limit: requests with a valid agent token are counted per token.
- The confirmation dialog cannot be closed while its request runs, a download interrupted by signing out is not saved, a backup removed meanwhile refreshes the list, server errors are translated in the English interface, and the backup schedule form wraps on phones.
- A backup removed by rotation while the password was being checked returns 404 instead of 500.
- `ops/install.sh` picks only stable release tags, works in `compose.caddy.yml` mode on the first start, and a rerun on an installed panel no longer switches the version (use `ops/update.sh`).
- The panel refuses to start with `NODEROOST_ADMIN_PASSWORD` longer than 128 characters (login was impossible) and warns in the log and audit when a changed `NODEROOST_ADMIN_USER` creates a second account.
- Changing the company name is recorded in the audit log.

### Changed

- `ops/update.sh` takes a full Postgres dump (`data/pre-update/`, root only, last 3 kept) before switching versions and stops if it fails. The rollback hint shows the schema revision and how to restore the dump, and it is also printed when any step after the `.env` change fails. The script checks the install path and warns when the database password has characters that break the connection string.
- `ops/ipv6-net.sh` always warns about `private_ranges` when it turns IPv6 on.
- vite 8.4.5.

## [0.29.0] - 2026-12-21

### Security

- Downloading a backup and creating a Headscale API key now ask for the current password, and for a 2FA code when 2FA is on, the same as changing the password. The archive holds the Headscale database, the CA key and the panel settings, and an API key gives full access to Headscale past the panel. Before, a stolen session token was enough for either. A downloaded archive is also recorded in the audit log.

### Changed

- The backup download is `POST /api/backup/file/{name}` with `{"password": ..., "otp": ...}` in the body instead of `GET`. `POST /api/apikeys` takes the same `password` and `otp` fields. Without a code while 2FA is on, both answer 400 `otp_required`.

## [0.28.1] - 2026-12-21

### Security

- Clients coming over IPv6 reached the panel with the Docker network gateway address (`172.x.0.1`) instead of their own. Docker publishes Caddy's ports on `[::]` too, and while the container network has no IPv6, Docker's userland proxy passes such connections on from the gateway. `NODEROOST_ALLOW_IPS` checked that address, so with `private_ranges` in it the panel was open to every IPv6 client. The login audit recorded the gateway, and all IPv6 clients, node agents included, shared one rate limit. The new `compose.ipv6.yml` gives the container network IPv6, and Docker then keeps the client address. `ops/install.sh` and `ops/update.sh` add it to `COMPOSE_FILE` when Docker can create such a network (Docker 27+ with ip6tables), otherwise they stay on IPv4 and warn. The switch recreates the container network once: the panel containers are removed and started again, the data stays. `NODEROOST_IPV6=0` in `.env` keeps IPv6 off. With caddy-docker-proxy the ports belong to the proxy, so create its networks with `--ipv6` (see `deploy/caddy-proxy.example.yml`).
- `ops/install.sh` warns that `private_ranges` in `--allow-ips` also matches Docker's own addresses, other containers on the server included.

## [0.28.0] - 2026-12-20

### Security

- A backup archive can no longer carry commands into the join scripts through the CA root. The certificate went into the scripts (and into `/ca/install.sh`) as stored, inside a heredoc, so a doctored `ca_cert` in `panel.json` could close the heredoc and run its tail as root on every new machine. The scripts now get only a certificate re-serialized from its parsed form, and a restore keeps the archive's CA only as a matching certificate and key pair of a real CA. DNS names from an archive go through the same checks as in the API.
- 2FA codes are also limited per account: 10 wrong codes in 5 minutes block code entry for that account for 15 minutes from every address, and an alert says that the password is known to someone else. Before, the limit counted only sources, and whoever knew the password could try codes from every /64 of their prefix.
- `ops/install.sh --ufw` now allows the ports sshd actually uses (from `sshd -T`, its listening sockets and an active `ssh.socket`) instead of only 22/tcp, and opens them before the default deny. With SSH on another port the firewall used to cut off new SSH sessions. If no SSH port can be found, ufw is left untouched and the script prints the commands to run by hand.
- `ops/data-owner.sh` also removes group and world write access from a service directory (`data/postgres`, `data/caddy`, `data/headscale/lib`, `data/headscale/run`) after taking it back from the backend user.
- `ops/restore.sh` extracts only the files a NodeRoost backup contains (`panel.json`, the Headscale database, config, extra records and keys) instead of the whole archive.
- `ops/update.sh` and `ops/install.sh` check that `NODEROOST_EDGE_SECRET` has letters and digits only and is at least 32 characters long, since the value ends up in an nginx regular expression.
- `ops/backup-offsite.sh` stops when it cannot create a temporary file instead of writing to a predictable path in `/tmp`.

### Changed

- `ops/update.sh` takes a backup with the panel's own code (`python -m app.backup`) before it switches to a new version and stops before touching `.env` if the backup fails. The archive's path is shown in the rollback hint. Versions without this command (including 0.27.0, which you update from now) only get a warning. `NODEROOST_UPDATE_SKIP_BACKUP=1` skips the backup.
- `ops/update.sh` pulls all missing images of the new version (Headscale, Caddy) before it changes `.env`. A registry failure used to leave `.env` on the new version with the old containers running.
- `.env.example` no longer pins the Headscale image, so manual installations follow the release. `ops/update.sh` warns when `.env` pins a registry Headscale image that differs from the release default. A locally built image (`local/...`) gets a short note only.
- `deploy/caddy-proxy.example.yml` pins `caddy-docker-proxy` 2.13.1 by digest.
- New nodes get Tailscale 1.106.6. Version 1.106.7 from 0.26.0 is published on pkgs.tailscale.com only for macOS and Android, so joining a new Linux or Windows node with the default version failed with a 404. CI now checks that the default version is published for Linux and Windows. Installations with the version set in the panel are not affected.
- `NODEROOST_METRICS_INTERVAL=0` no longer stops the whole collector: the same loop sends node alerts, approves agent routes and moves node settings on reconnect. Zero now means the default minute.
- Agent release 15.

### Fixed

- An agent no longer switches IP forwarding off for the whole machine when a node stops routing. It remembers the values from before the first change and restores them, leaves them alone when there is no such record, and never switches forwarding off on a host with Docker, containerd or CNI. Before, removing the last route or the exit node cut off the network of the containers on that host. Removing the agent also removes the forwarding pinned by the panel.
- A node can no longer be an exit node and use a forced exit through a gateway at the same time, in either order. Tailscale refuses that, and the agent failed every minute without applying its routes either.
- When a gateway is deleted outside the panel (`headscale nodes delete`), the collector removes the references to it, so devices with a forced exit through it are not left without internet.
- A failed automatic backup is retried after an hour instead of a full interval.
- A JSON reply from Headscale that is not an object counts as a Headscale error, so the self-check alert fires.
- Duplicate agent routes are saved once.
- Host helpers in `/lib65/noderoost` are replaced through a temporary file and a rename instead of being rewritten under a running script.
- The Headscale config check in `ops/hs-apply.sh` and `ops/restore.sh` has a time limit and removes a hung container. `ops/restore.sh` waits for the helper's lock for at most 5 minutes, and both systemd units have `TimeoutStartSec`.
- The frontend accepts API requests up to 3 MB, so saving a large ACL policy no longer fails with nginx's default 1 MB limit.
- `ops/install.sh` no longer exits silently under `pipefail` when the public IP cannot be detected or the Headscale API key cannot be created. `--dir` and `--version` are checked for allowed characters.
- Frontend:
  - directions with several sources show their names and are grouped by the actual set of sources, not by "3 nodes";
  - the "Routes" window stays open while you add or remove routes, and the same subnet written differently is not added twice;
  - a repeated Enter no longer creates a duplicate direction, and "Check addresses" is not overwritten by an older poll;
  - an empty "remember device" field is no longer saved as 0 (which forgot all devices), and 0 asks for confirmation;
  - an expired session leads to the sign-in screen in the 2FA, CA and agent views too;
  - the Tailscale mirror status poll backs off and stops after repeated errors;
  - plural forms in Russian and English, the "any port" label in English, numbers in the interface language;
  - a backup interval outside the presets is shown as is, and "Copies to keep" can be cleared while typing;
  - the "+ role" button accepts the same names as the backend and explains a refusal;
  - the access target list says how many entries are hidden, DNS rows and the route field have accessible labels.

## [0.27.0] - 2026-12-20

### Changed

- The backend image is built on Alpine (`python:3.15.3-alpine3.25`) instead of Debian. The Debian base kept High vulnerabilities without a fix from the distribution in glibc, libstdc++, SQLite and libacl, and these libraries cannot be removed from a Debian image. Python and all dependencies stay the same: every package from the lock file installs as a ready musl wheel with hash checks, and the image installs nothing from source. The user keeps uid and gid 10001, so existing data directories need no changes.

### Fixed

- The frontend image build checks right after `npm ci` that the native module of the bundler loads. npm silently skips a platform package it failed to download, and the broken layer stayed in the build cache, so every retry of a local build (`install.sh --build`, `update.sh` without published images) failed the same way.
- CI also runs the backend tests inside the built image, since the image runs on musl and the main test job runs on glibc.

## [0.26.2] - 2026-12-20

### Security

- The backend image no longer contains `perl-base`, the `util-linux` tools (`mount`, `login`, `bsdutils` and their libraries) and `ncurses-bin`. The backend does not run external programs, and these packages carried vulnerabilities that Debian does not fix (two Critical ones in Perl's Module::Load). The packages are removed in the last build step, the package database stays consistent, and image scanners see exactly what is in the image.

## [0.26.1] - 2026-12-20

### Security

- With `compose.caddy.yml` the proxy network is usually shared with other projects, and any container on it could reach the panel past `NODEROOST_ALLOW_IPS`, send its own `X-Forwarded-For` (and so pick the key of the login rate limit) and call the headscale management API that is closed from the outside. Now only the frontend is on that network, and it drops every request without the `X-Noderoost-Edge` header that Caddy sets from `NODEROOST_EDGE_SECRET` in `.env`. headscale stays on the internal network: the control server's domain goes through the frontend on port 8081, which blocks `/api/v1` and `/swagger` again. `ops/update.sh` creates the secret on existing installations, `ops/install.sh` on new ones.

## [0.26.0] - 2026-12-20

### Security

- A backup archive can no longer carry code onto the nodes: on restore, `tailscale_version` must look like a version (otherwise the current value stays), the alert fields are checked like in the API, the agent settings (routes, exit, token) are checked for format, and the one-hour join links are not restored at all. The panel also ignores a stored client version that is not a version, since it goes into the join scripts the node runs as root.
- `ops/data-owner.sh` no longer changes ownership deeper than one level in the backend's directories: between `find` and `chown` the backend could replace a nested directory with a symbolic link and make root change the owner of any host file. A symbolic link put in place of a directory while ownership was changed is now removed instead of being left to be trusted later.
- A saved Telegram bot token is no longer sent to a new Bot API address: changing the address requires entering the token again. Before, a session token was enough to send the bot token to any server with one test alert.
- A destination that stopped resolving keeps its "public" mark after its addresses are dropped (7 days): a domain taken over later and pointed at an internal address needs the "Refresh" button again instead of being accepted by the background refresh.
- Routes into the tailnet itself (100.64.0.0/10, fd7a:115c:a1e0::/48) are never approved and never sent to an agent, also for records saved before the input checks.
- Changing the password with 2FA enabled now requires a 2FA code. Step-up checks (current password, 2FA code) count IPv6 clients per /64, reserve the attempt before checking and run bcrypt off the event loop, like the login.
- Giving a role to a device, or turning a server with a role into a device, is refused when access rules target that role: the policy drops device roles from rule targets, and the rule silently stopped working for every server with that role.
- nginx no longer writes join and agent tokens from request paths to its error log when the backend is unavailable.
- The landing page is served with its own nginx config: no version in responses, a strict Content-Security-Policy and the usual security headers.
- `ops/install.sh` checks domains, `--allow-ips`, `--public-ip`, the detected public address and the new API key before writing them into `.env` and configs.
- Release images are built without the layer cache, so security updates of base packages reach the image. Workflow permissions are set per job, and CI checkouts do not keep the token.

### Changed

- Backend on Python 3.15.3, SQLAlchemy 2.1, FastAPI 0.168, uvicorn 0.58, cryptography 51 and the rest of the dependencies at their latest versions.
- Headscale 0.29.8 (fixes connections between Tailscale 1.106 and older clients), built with Go 1.27.5. New nodes get Tailscale 1.106.7.
- PostgreSQL 18.7 on Alpine 3.25, nginx 1.31.11, Node 26.15.1 for the frontend build, React 19.3, Vite 8.4, TypeScript 7.1.
- GitHub Actions updated to their current major versions.

### Fixed

- `ops/update.sh` waits for the backend to answer `/api/health` and fails with rollback hints (previous version and commit) instead of reporting success while a failed migration restarts the backend in a loop. It builds images locally only when the registry has no such release (or with `NODEROOST_UPDATE_BUILD=1`); a network error or rate limit now stops the update and leaves the running stack untouched.
- `ops/restore.sh` works on Ubuntu 26.04: its default coreutils (uutils) `install` rejects numeric owners, and restoring a backup failed with "invalid group: '10001'". It also restores into the installation it is run from, not into `/opt/noderoost` when both exist, and says plainly when python3 is missing instead of rejecting every archive as damaged.
- After a reconnect, the agent on the machine kept working: a token issued for the new node record by opening its card no longer replaces the token of the installed agent.
- Automatic backups keep their interval across restarts (the last time comes from the newest archive): frequent restarts no longer rotate good archives out. A failure to read the backup settings raises an alert. Temporary files left by a killed backup are removed.
- A private name such as `nas.lan` no longer keeps the route for the whole `lan` zone forever after its last record is deleted: the zone route is removed at the next DNS settings change or the next config rewrite.
- The headscale down alert and the silent agent alert are retried when no channel accepted them.
- Errors building the access policy are logged instead of being swallowed. DNS lookups for directions time out after 5 seconds.
- Frontend: the node card no longer jumps to another node and closes open dialogs when the node drops out of the filtered list; routes by domain use all its addresses; CA download handles an expired session; the routing page clears a stale polling error; the access page and DNS page show node list errors; log tabs no longer mix results; dialogs have dialog semantics for screen readers; remaining Russian strings in the English UI are translated.

## [0.25.28] - 2026-12-08

### Security

- Directories under `data/` now belong to root, and the panel writes to them through its group (10001) with the sticky bit set: the backend keeps creating and replacing its own files (backups, headscale config, package mirror, heartbeat, helper flags) but can no longer rename or replace a directory. Before, the backend owned `data/`, `data/headscale` and the directories in them and could swap a directory that Docker mounts into a root container (the headscale config, the package mirror, the PostgreSQL data) for a symbolic link to any host path. `ops/data-owner.sh` switches existing installs on update; `ops/restore.sh` applies the same layout after a restore.

## [0.25.27] - 2026-12-07

### Security

- The backend image installs OpenSSL 3.5.10-1~deb13u1 (openssl, libssl3t64, openssl-provider-legacy) from Debian security over 3.5.9 from the Python base image, closing the fixed High findings of the image scan.

## [0.25.26] - 2026-12-07

### Security

- Parallel wrong logins can no longer outrun the login lockout: each attempt reserves its place in the limit before the password is checked, so a burst of requests gets at most the allowed number of tries. Password checks run off the event loop (at most two at a time), so a burst of logins no longer stalls the rest of the panel.
- The login limit counts IPv6 clients per /64: one host can no longer get a fresh limit by changing the low bits of its address. When the limit table is full, the oldest entries are dropped: before, 10,000 addresses of an attacker closed login and agent requests for everyone else.
- Slow password guessing (about one try every half minute) raises the lockout alert again; before, the alert fired only for a fast burst. Repeated lockouts are reported at most once in 10 minutes with the number of lockouts since the last message.
- Shortening the trust period for remembered devices now applies to devices that were remembered before: one remembered for a year stops skipping 2FA as soon as the period is set to a week.
- The emergency password reset from `.env` (`NODEROOST_ADMIN_PASSWORD_RESET`) leaves an entry in the panel log: a flag forgotten in `.env` resets the password and 2FA on every start.
- Node routes (approval in the panel and routes of the agent) reject public prefixes wider than /16 (for example 128.0.0.0/1, a full tunnel in disguise) and machine-local addresses (127.0.0.0/8, link-local and the cloud metadata address 169.254.169.254). Exit routes 0.0.0.0/0 and ::/0 are approved as before. Such routes announced by a node are no longer approved automatically.
- Host helpers (`ops/data-owner.sh`, `ops/restore.sh`, `ops/hs-apply.sh`, `ops/hs-logs.sh`) refuse to work through symbolic links in `data/` that root did not create: the backend owns these directories and could otherwise make a root script write or change ownership elsewhere on the host. Symbolic links set up by the administrator (for example, data on another disk) keep working.
- API responses are sent with `Cache-Control: no-store`, so the browser does not keep network data and backup archives in its cache.
- The `/ca/install.sh` script wrote the certificate to the file system root: the temporary directory it uses was never created. It now creates its own temporary directory and removes it afterwards.
- GitHub Actions in the CI and release workflows are pinned to commit SHAs.

### Fixed

- After the panel itself was down, agents were reported as silent all at once: the silence of an agent is now counted from the panel start. Silent agents are reported in one grouped message (the list is capped at 30 names) and respect the down alert delay.
- A down alert that no channel accepted is retried at the next check instead of being lost.
- The headscale self-check waits for the down alert delay like the other down alerts.
- The node card stays open while the node reconnects and briefly drops out of the list. A failed node list load shows the error instead of an endless "loading", and so does the routes dialog.
- The panel log shows readable names for 30 more actions (logins, 2FA, devices, alerts, CA, agents, directions, network names, backups).
- The browser no longer caches the frontend `index.html`, so a panel update is picked up without a hard reload. Hashed assets are cached for good, and a missing asset returns 404 instead of the page.
- The backend image no longer installs the package with pip: that pulled the latest build tool from PyPI without hashes, past the lock file. The code is imported from `/srv` directly.
- The landing image gets the same package updates as the frontend image (OpenSSL, zlib, libxml2, libexpat, busybox).
- `ops/check-consistency.py` also checks the version in `frontend/package-lock.json`.

### Documentation

- Manual install: run `sudo ops/data-owner.sh` before the first start and after creating the headscale key, then `sudo ops/update.sh` to install the host helpers.
- Behind one more proxy: set `NODEROOST_TRUSTED_PROXY_HOPS=2`, publish headscale with an override if the proxy is not in the same Docker network, and drop the `X-Noderoost-Agent` header from proxy logs.
- Uninstall also stops the host helper units and removes the cron files. The English section about who may reach the panel no longer says it is open to everyone by default.
- The headscale API key example is created for 3650 days.

## [0.25.25] - 2026-12-02

### Security

- The frontend image installs busybox 1.37.0-r32 (with busybox-binsh and ssl_client) over 1.37.0-r31 from the nginx base image, closing a High finding of the image scan.

## [0.25.24] - 2026-12-02

### Security

- The frontend image installs libxml2 2.13.9-r5 and libexpat 2.11.0-r0 over the builds shipped in the nginx base image (2.13.9-r3 and 2.10.0-r0), closing the High and Medium findings of the image scan.

## [0.25.23] - 2026-12-02

### Added

- Alert settings get a delay for down alerts: "Report a server or the panel going down if it is down for more than N minutes". Outages shorter than that (night network maintenance, for example) pass without notifications, and "back online" comes only after a "down" message. A delayed message says how long the server has been down, and its recovery says how long it was down. The host watchdog reads the same setting from the panel heartbeat and waits as long before reporting that the panel is silent or that the alert channel fails. The status in the panel still changes right away. The default is 0: alert at once, as before.

### Fixed

- A new install builds the PostgreSQL image again: Alpine had dropped the exact OpenSSL and libxml2 builds pinned in its Dockerfile, so the build failed. The PostgreSQL and frontend images now require at least OpenSSL 3.5.10-r0 (and libxml2 2.13.9-r5 for PostgreSQL) instead of exact builds, so the next package update in Alpine no longer breaks the build.
- The warning about an internal name that leads to a device no longer suggests granting access: access rules cannot grant access to devices. It now suggests making the target a server or turning mesh DNS off for those nodes.

## [0.25.22] - 2026-11-24

### Added

- The internal-name warning gets an "Allow access" button. On the DNS page it opens the usual access dialog for the name's target with every node that cannot reach it already selected; in the node card, with that node selected. The port defaults to HTTPS (443) and can be changed; nothing is saved until the dialog is confirmed. The button appears only when the target is a regular server: rules to devices and admin devices are dropped by the policy anyway.

## [0.25.21] - 2026-11-24

### Added

- The DNS page warns when a name leads to a mesh node that some nodes cannot reach. Headscale hands internal names to every node that uses mesh DNS, while access comes from rules: such a node gets the mesh address instead of the public one, and the service disappears for it (for example, a monitoring agent on a newly joined server stops reaching its panel). The warning lists those nodes; reachability is computed from the same policy that is sent to Headscale, including admin devices and routing directions.
- The node card lists internal names whose target this node cannot reach.

## [0.25.20] - 2026-11-24

### Security

- The backend image is rebuilt on the current `python:3.14.10-slim-trixie` (Debian 13.8): glibc `2.41-12+deb13u5` and OpenSSL 3.5.9 instead of 3.5.7.
- The frontend image moves to `nginx:1.31.10-alpine`, which no longer ships `libxml2`.
- The PostgreSQL image installs `libxml2` 2.13.9-r3 alongside the pinned OpenSSL packages.
- Mako 1.4.3 (an Alembic dependency) replaces 1.3.12.

## [0.25.19] - 2026-11-23

### Changed

- New CA roots are for TLS servers only (extended key usage `serverAuth`). Name constraints do not cover certificates without DNS names, so a leaked root key could previously sign code or mail that connected Windows and macOS machines would trust. Existing roots are unchanged; the DNS page now shows a root's purpose, and issuing a new root brings the restriction.
- The join and CA install scripts for macOS trust the root for TLS only (`security add-trusted-cert -p ssl -p basic`), including roots issued earlier.
- The agent checks the panel root against a frozen copy of the public TLD list (`agent_tlds.txt`) instead of the current one. Updating `public_tlds.txt` no longer makes new nodes refuse a root issued earlier. The generated agent script is unchanged, so no agent update is needed.
- The DNS page warns when the public TLD list gained domains the current root does not exclude; the panel still refuses to sign them. `ops/build-tlds.py` keeps domains that IANA has retired.

## [0.25.18] - 2026-11-23

### Fixed

- Agent release 14. During a self-update the agent no longer passes the state address with its token to `sed` as an argument, where any local user could read it from the process list; the substitutions go through a file in the agent's private temporary directory, and that directory is removed after the update. If the temporary directory cannot be created, the update is postponed instead of writing files to `/`.
- The agent writes `apply.sh` to a new file and swaps it in, so an interrupted write no longer leaves a truncated script that the timer keeps running.
- The agent rejects certificate names that start with `-`; such a name would have reached `cert-hook.sh` as an option.
- A setup script no longer embeds the signing key when the panel image has no readable release number. A node with release 0 would have accepted any signed release, including the oldest one.
- Certificates are not issued for names that look like IP addresses (`10.0.0.1`).

### Changed

- The agent's self-update is now covered by tests that run the generated script: signature, substituted values, token visibility and cleanup.
- To get the fixed agent, nodes need the update: "Update the agent" on the node card or "Update agents (N)" in the node list.

## [0.25.17] - 2026-11-23

### Fixed

- Keep syncing route approvals for the other nodes when Headscale rejects one node. Previously a single failing node stopped the sync for every node after it, in every cycle.
- Refuse a forced exit through the node itself and a forced exit on an exit gateway. The agent could not apply such a state and failed on every run.
- Revoke the exit approval when the exit gateway is turned off, even if the exit was approved manually before the gateway was turned on. Turning on the gateway now hands that approval over to the panel.
- Do not switch a routing destination from public addresses to an internal one (10.x, 172.16.x, 192.168.x) during the background refresh. The previous addresses stay and the destination shows an error; the Refresh button accepts the change.
- Drop the stored addresses of a routing destination whose domain has not resolved for 7 days instead of keeping them forever.
- Write the CA key and certificate in one transaction, refuse to sign with a key that does not match the root, and never issue a certificate that outlives the root.

## [0.25.16] - 2026-11-23

### Fixed

- Never let a node marked as a device route a subnet or act as an exit node. Approving routes in the node card and setting routes or exit in the agent settings are refused for such a node, the background route sync skips it, and routes the panel approved for it earlier are revoked. Previously other nodes could reach a subnet or the internet through a device and see it as a peer, which broke device isolation. A server with approved routes or agent routes can no longer be switched to a device until they are removed.
- Store routing destinations in canonical form. A subnet written with host bits (`10.0.0.5/24`) or a netmask is saved as `10.0.0.0/24`, and destinations saved earlier are normalized when routes are built. Previously such a prefix made `tailscale set` on the exit node reject the whole route list, so no route changes applied on that node.
- Keep an exit revoked when a device reconnects. Permissions moved to the reconnected node now come from its current panel record, so removing a gateway while the device was reconnecting no longer brings back its exit or a forced exit through that gateway.
- Answer the agent of a node deleted outside the panel (for example with `headscale nodes delete`) with 404 and stop issuing it certificates for internal names. While Headscale is unreachable, agents are served as before.

### Changed

- CI checks the agent release signature with the public key that is embedded into nodes (`backend/app/agent_dist/agent.pub`) and requires it to match `agent-signing/noderoost-agent.pub`.

## [0.25.15] - 2026-11-22

### Fixed

- Continue an update with the new `ops/update.sh` when the update itself changes the script. Fixes to the update script now take effect in the same run instead of the next one.
- Keep PostgreSQL running when its image has not changed. Local images are built without the default provenance attestation, so a cached rebuild produces the same image and Docker Compose no longer recreates the database on every update.

### Changed

- Label published images with `org.opencontainers.image.revision`, the commit they were built from.
- Remove an unused interface string and show the Headscale product name as is in the logs summary.

## [0.25.14] - 2026-11-22

### Fixed

- Keep the published backend and frontend images when Headscale runs from a locally built image (`NODEROOST_HEADSCALE_IMAGE`). `ops/update.sh` now pulls only the panel images, so a Headscale image that is not in a registry no longer makes it rebuild the panel from source on the server. Docker Compose still pulls a missing Headscale image when it starts the stack.
- An update runs the `ops/update.sh` that is already installed. With a locally built Headscale image, check out the release first (`git fetch --tags && git merge --ff-only v0.25.14`) and then run `sudo ops/update.sh`.

## [0.25.13] - 2026-11-22

### Fixed

- Show the operating system and country flag of a newly added server right away. The panel's cache of Headscale node details now notices changes that Headscale has written only to its SQLite write-ahead log.

## [0.25.12] - 2026-11-20

### Fixed

- Make one notification attempt for each continuous alert-channel outage and one when the channel recovers, even if delivery confirmation is unavailable.
- Prevent overlapping watchdog runs from duplicating alerts by locking and atomically updating the watchdog state.
- Keep retrying panel-down alerts until delivery is confirmed.

## [0.25.11] - 2026-11-19

### Security

- Pin FastAPI 0.163.2 and OpenTelemetry API 1.45.2. Update the backend's Debian zlib package to include DSA-6613-1.
- Use Nginx 1.31.9 for the panel and landing page, with Alpine OpenSSL 3.5.9-r1 and zlib 1.4-r0. Update the optional standalone TLS proxy to Caddy 2.11.9.
- Use PostgreSQL 18.7 with patched Alpine OpenSSL. Compose builds the database image from its pinned base.
- Build the optional Headscale 0.29.7 image with Go 1.27.4 and retain the IPv4 reverse DNS patch.
- Default new enrollments to Tailscale 1.104.7. Custom enrollment version settings and already installed clients remain unchanged.
- Fix upgrades from a checked-out release tag. Prepare images before saving the target version in the installation settings.

### Fixed

- Restore country flag generation in the frontend image and build that image in CI.

## [0.25.9] - 2026-11-15

### Fixed

- Agent 13 reports failed panel polls with the curl error code, HTTP status and duration while keeping tokens, addresses and response contents out of diagnostic messages.
- Incomplete responses, including interrupted HTTP 200 responses, are rejected. Temporary failures keep enrollment and the scheduled retry working.
- Add an optional, pinned Headscale 0.29.7 build with the upstream IPv4 reverse DNS fix. Octet-aligned address pools use fewer reverse routes to avoid the systemd-resolved domain limit while preserving PTR coverage. Deploying the panel does not switch the Headscale image automatically.

## [0.25.6] - 2026-11-09

### Security and reliability

- Reject stale access-rule edits and keep role and forced gateway changes consistent with Headscale.
- Preserve server metadata during concurrent edits. Make failed deletions retryable and restore the list after failed moves, hides or restores.
- Reattach gateway access only after the replacement node is verified. Preserve pending Headscale DNS changes until a healthy restart and block routes that shadow the control endpoint.
- Validate backup contents before maintenance and restore Headscale files if a panel import fails.
- Bound rate-limiter memory, keep agent tokens out of backend access logs and command arguments, secure session cookies behind HTTPS proxies, and tighten agent trust checks for internal certificate authorities.
- Improve two-factor sign-in, links to nodes, and error feedback in settings. Refresh the Python and nginx base images.

## [0.25.5] - 2026-11-08

### Fixed

- Prevented split DNS from forwarding unknown names back to the Tailscale client. Mesh overrides keep their private answers, and unknown names in isolated zones return NXDOMAIN.
- Public subdomains under an override use the DNS servers configured in the panel, when present. Sibling public names keep their usual resolution.
- After upgrading, click **Apply** on the DNS page once to refresh legacy split routes.

## [0.25.4] - 2026-11-08

### Fixed

- Linux enrollment now warns when MagicDNS is enabled but the system resolver cannot resolve the node's full name. The warning points to the local firewall and leaves the connection active.
- Successful Linux enrollment exits cleanly when run with /bin/sh.

## [0.25.3] - 2026-11-07

### Added

- Set an optional company name in Settings to identify this NodeRoost instance in the browser tab after signing in.
- Saving updates the tab title immediately and keeps it after a reload. Clear the field to restore the default NodeRoost title.

## [0.25.2] - 2026-11-02

### Fixed

- Local cleanup after deleting a node is saved in one database transaction.
  Node metadata, gateway choices, agent settings, access rules, routing and DNS
  references are either saved together or rolled back together on failure.
- Retrying deletion after headscale has already removed the node now completes
  local cleanup when headscale returns HTTP 404. Authentication, network and
  other errors still fail without changing local settings.

Regression tests cover failed writes and commits, lost responses, repeated
deletion and concurrent agent polling while preserving unrelated settings.

## [0.25.1] - 2026-11-02

### Fixed

- Deleting an exit gateway removes it from each node's allowed gateways and
  clears forced exit settings on affected nodes. Other gateway permissions and
  unrelated settings are preserved. A rejected headscale deletion leaves local
  settings unchanged.
- Failed Hide and Restore actions keep their error visible after the node list
  refreshes.

Regression tests cover successful and rejected gateway deletions, including
cleanup of node, agent, access rule, routing and DNS references.

## [0.25.0] - 2026-11-01

### Changed

- Servers and devices use a compact grouped list beside the selected node's
  details. Search, status filters and node actions stay within reach while
  switching between nodes. On narrow screens, the list opens into a detail
  view with a back button.
- Refreshed the public website and README galleries with screenshots of the
  running React interface using demonstration data. A loopback-only demo
  server makes it possible to inspect the interface without a live tailnet.

## [0.24.1] - 2026-10-31

### Fixed

- Mirror download progress resumes when Settings is reopened or the page is
  refreshed during a download. The button becomes available when the download
  finishes. Leaving Settings stops polling and discards pending responses.

## [0.24.0] - 2026-10-29

### Added

- **A progress bar for the local binary mirror.** Six files of some thirty
  megabytes each take minutes, and all that time the button said "Loading..."
  and nothing else - no way to tell whether anything was happening. There is now
  a bar, the megabytes done and total, a percentage, and which file is being
  fetched right now. Until the server states a response length the bar does not
  invent percentages; it just shows that work is going on.

### Fixed

- **The mirror download request no longer hangs until the download ends.** The
  panel used to answer only once all six files had landed on disk: the request
  ran into the reverse proxy timeout and the button looked broken, while the
  download was in fact running. The endpoint now answers at once, the download
  proceeds in the background, and the panel asks for its progress separately.
  Clicking again does not start a second download on top of the first.

## [0.23.1] - 2026-10-26

### Security

- **A node would accept a CA root that was limited in name only.** The panel's
  root goes into the system trust store, where everything on the machine starts
  trusting it - apt, pip, curl, the browser. The fingerprint from the state
  proves nothing here: it is named by the same panel that sends the root, so the
  only real protection is the name constraints inside the root itself. The agent
  treated them as sufficient whenever the word "Excluded" appeared anywhere in
  the extension: a root with a single made-up exclusion passed the check and was
  then good for any site at all. A compromised panel - or whoever gained rights
  in it - could have planted a TLS-intercepting root on every node this way.

  The agent now checks what the constraints actually say: either a permitted
  list of names, or an exclusion covering the whole public space - both IP
  ranges and the fifteen hundred top-level domains the panel puts there. A test
  runs that very code against four roots, the forgery among them.
- **Size caps on everything the panel sends a node.** The state, the manifest,
  the signature, the template, the root and the certificates all fit in tens of
  kilobytes; without a cap a single response could fill a node's disk before
  anything had a chance to inspect it.
- Agent release 10 is published. Nodes on release 9 pick it up with the usual
  update button - the update mechanism itself has not changed.

## [0.23.0] - 2026-10-26

### Changed

- **The agent is now visible on the node card itself, not only in the "Routes"
  window.** An "Agent" line sits next to the client version and says one of
  three things: running, installed from the previous release (with an "Update
  the agent" button right there), or not installed (an "Install" button opens
  the window with the command). All of this used to live in the routes window,
  so answering "is the agent up to date?" started with remembering that it hides
  there.

### Added

- **An "Update agents (N)" button on the server list - for every node that has
  fallen behind the release at once.** Going through the cards one by one is
  rarely finished when there are a dozen nodes, and part of the network stays on
  an old script that does not understand what the panel now offers. The button
  shows up only when such nodes exist and the script is signed by this version
  of the panel; nodes with a current agent, and nodes that never had one, are
  left alone. The request is the same as for a single node: the node checks the
  signature and the release number itself, so the panel gains no power to run
  arbitrary code on it. Who updated how many nodes goes into the audit log.

## [0.22.0] - 2026-10-26

### Added

- **Remembered devices: on your own machine the 2FA code is asked once every 30
  days instead of every single sign-in.** Typing a code ten times a day is the
  surest way to turn the second factor off altogether, which leaves the panel on
  a password alone. Sign-in with a code now offers a "do not ask for a code on
  this device" box, and after that the login and password are enough. The
  password is always required: a device only drops the second factor, so a
  stolen cookie without the password gets nobody in, and signing in from someone
  else's machine still needs the code.

  The period is set in the 2FA window, 30 days by default; zero restores the old
  behaviour and forgets every device at once. The same window lists them: which
  browser, from which address, until when, with "Forget" and "Forget all" for a
  lost laptop. The period does not extend itself - otherwise "once a month" would
  become "never". Changing the password or turning 2FA off also clears the list:
  a password is changed precisely when one suspects it is known.

  The browser keeps an HttpOnly cookie with a random value; the database holds
  only its sha256. Granting and revoking trust are written to the audit log.

## [0.21.0] - 2026-10-24

### Changed

- **The agent token no longer travels in the request path - it goes in the
  `X-NodeRoost-Agent` header.** In the path it ended up in the reverse proxy
  access log, in the shell history on the node and in the `Referer` of nearby
  requests, and that token can order a certificate for the node's internal name
  signed by the panel's own root. The old `/agent/<token>/...` path still works:
  otherwise every agent already installed would have dropped off at once. There
  is no fifth placeholder in the template - an old agent updating itself
  substitutes exactly the four it knows about and would have left a new one
  empty, so the new agent derives both the token and the base address from the
  same `@@STATE_URL@@`.

### Added

- **The node card now shows when the agent token was issued, with a "Re-issue"
  button.** The token was handed out once and for good: if it leaked, there was
  nothing to rotate. There is deliberately no hard expiry - an expired token
  would silently kill the agent on a working node; instead the panel shows the
  issue date, and re-issuing asks for confirmation and hands over the install
  command right away, with the old token dying at that moment. Re-issues are
  written to the audit log.

### Fixed

- **A join link kept working for a full hour after a machine had already been
  installed with it.** Anyone who caught sight of it (over a shoulder, in a
  chat, in browser history) could join THEIR machine to the network and pick up
  the settings prepared for someone else's. The first hand-out now starts a
  short clock: ten minutes for the retries of whoever is standing at the console
  (the command died halfway, sudo was missing), after that the link is closed
  even if the hour has not run out.
- **On sqlite the panel started answering the agent with a 500 once the first
  certificate had been issued.** The date columns are declared with a timezone,
  but only Postgres stores one: sqlite hands the same value back without it and
  the "time to renew?" check died on the subtraction. It broke not at startup
  but on the first agent poll after a certificate was issued, leaving the node
  without its routes. sqlite is the default from the settings, so this hit every
  install that is not on Postgres.
- **A comment in the agent body ran `tailscale up --reset` on the node during
  install.** The body of apply.sh is written to the node inside an unquoted
  heredoc, so the shell parses it while writing, and the comment had the command
  name in backticks. On a node already connected to headscale tailscale refused
  to change the login server, so the error only littered the install output, but
  the command's output was spliced into the script text in place of the
  backticks. A test now keeps backticks and unescaped `$(...)` out of that body.

## [0.20.4] - 2026-10-24

### Fixed

- **The automatic backup stopped working once the backend dropped root.**
  headscale's node database and its private keys are mode 0600 owned by root (it
  writes them with umask 077), and the backend reads them: that is where the copy
  for the backup and the client version for the node cards come from. As uid 10001
  the read hit `Permission denied`, and the panel sent a "backup was NOT created"
  alert. `ops/data-owner.sh` now gives that directory to group 10001, read-only,
  and leaves headscale as the owner. One pass is enough for `-wal` and `-shm` too:
  sqlite creates them with the database file's own permissions rather than the
  process umask (verified by restarting headscale). On a fresh install
  `ops/install.sh` calls the script a second time, after headscale's first start -
  before that the database does not exist yet.

## [0.20.3] - 2026-10-24

### Security

- **Agent tokens sat in the logs in plain text.** The token is part of the
  request path (`/agent/<token>`) and `access_log` writes the full URI: the agent
  polls every minute, so every node's token ended up in the container logs, in
  docker's files on disk and in any log collector. That same token requests a
  certificate for the node's internal names. nginx now logs the path with the
  token cut out (`/agent/***`), the same for the join link (`/join/***`), and the
  query string is not logged at all. `deploy/Caddyfile` says how to hide the path
  if you turn on an access log of your own.

## [0.20.2] - 2026-10-24

### Fixed

- `ops/data-owner.sh` and `ops/check-consistency.py` landed with mode 644, that
  is without the executable bit. `ops/install.sh` and `ops/update.sh` call the
  first one and got "command not found" - on a fresh install that aborted the
  install entirely.

## [0.20.1] - 2026-10-24

### Security

- Dependencies with known vulnerabilities: certifi 2026.7.22 -> 2026.10.19
  (PYSEC-2026-4320) and the build-time vite 8.1.5 -> 8.3.5 (five advisories,
  among them command execution through launch-editor and serving files outside
  `server.fs.allow`). vite does not ship - it is a build tool - but it runs on
  developer machines.

## [0.20.0] - 2026-10-24

A sweep for vulnerabilities and loose ends: five independent passes over the
code, the scripts, the front end and the housekeeping. What came out of it:

### Security

- **Two paths from the panel container to root on the host.** The watchdog runs
  from cron as root and reads the heartbeat file the backend container writes.
  Its timestamp went straight into bash arithmetic, where an array index expands
  command substitution, so a crafted value ran commands as root outside the
  container. The alert settings were four free-form strings, and a newline in one
  of them added a second `key=value` line above the real one, redirecting where
  the host watchdog posts alerts - together with the bot token. A value starting
  with a dash was parsed by curl as an option. The timestamp is now digits only,
  alert settings reject control characters and are capped, the heartbeat is
  written as a single line, and the watchdog takes an address only when it looks
  like http(s) and passes it via `--url`.
- **The agent token sat in a file readable by everyone on the node** - and that
  token requests a certificate for the node's internal names from the panel CA.
  The agent directory and script are now `0700`, every temp file lives in a
  private `mktemp -d`, and the unit has `PrivateTmp`.
- **tailscaled was installed from an archive with no checksum at all**, while the
  package mirror happily published files whose `.sha256` was missing. The
  installer verifies the archive against the checksum from the same source and
  refuses without one; the mirror rejects a package with no checksum.
- **The installer no longer defaults to opening the panel to the internet.**
  Either `--allow-ips` or an explicit `--open-to-world` has to be spelled out.
- **Password guessing was counted per `X-Forwarded-For` address**, so a header
  got around it. The address is taken by the number of trusted proxies
  (`NODEROOST_TRUSTED_PROXY_HOPS`, 2 by default), right to left.
- **Enabling and disabling the second factor did not ask for the password** - a
  stolen session could move 2FA to itself. The password is now required, with its
  own attempt counter.
- **Logging out did not revoke the token**: it kept working until it expired.
- **The backend no longer runs as root in its container**, all kernel
  capabilities are dropped (`cap_drop: ALL`), and the Docker socket is mounted
  read-only in the caddy overlay.
- **headscale's gRPC listened on `0.0.0.0`** inside the same Docker network as
  the reverse proxy. The example config binds the loopback only.
- **Restore refuses symlinked paths inside an archive** and copies with `-P`;
  the offsite backup refuses a credentials file writable beyond root.
- Node ids are escaped into control-server paths, request bodies are capped,
  passwords longer than 72 bytes are no longer truncated in silence, and the
  audit-log username is capped.

### Fixed

- **Concurrent settings edits silently kept one of the two.** Settings live as
  one json blob per key, and every edit was read-modify-write with an await in
  the middle. Writes are serialized with a reentrant lock.
- **An empty node list from the control server pushed an empty policy** - deny
  all in Tailscale - wiped the in-network names file and the whole status
  history, without a single alert. A collector pass that sees no nodes while the
  last sample had some is skipped with a warning.
- **A revoke could be undone for a minute**: policy pushes from node handlers
  skipped the lock that pairs "save rules" with "push".
- **The Windows command did not work**: the backslashes in the path to
  `tailscale.exe` were eaten by a template literal, so people copied a path that
  does not exist.
- **Re-adding a machine the control server already knew wiped the description,
  group and subgroup** - while the dialog promised the settings were kept.
- **The Hidden section ignored search and the filter tiles**, and hiding all
  servers left the page saying there were no nodes at all. Search and filters now
  run through one funnel for both lists, and the empty state counts hidden nodes.
- **The offline highlight sat at 2.4:1 contrast in light theme** - worse than what
  it replaced. Light theme has its own danger and muted colors.
- Unapproving a route drops it from the agent config too; `exit_via` only accepts
  real gateways; a node that is already an exit gateway cannot be turned into a
  device; an agent cannot claim a release number that does not exist; clearing an
  alert channel in the UI no longer falls back to the env value.
- Self-update overwrote the running script while the shell was still reading it;
  forwarding was pinned in `sysctl.d` and never removed when the node stops
  routing; the panel root is only trusted on a node when it actually carries name
  constraints.
- The enrollment poll normalizes and checks the hostname before renaming; a slow
  poll cannot overwrite a fresher answer; removing a direction asks first; long
  names wrap; the edit dialog validates the name the way the add wizard does.
- 122 unused translation keys are gone (one in five), and the checker reports
  them from now on.

### Changed

- **The data directories move to an unprivileged user.** `ops/install.sh` and
  `ops/update.sh` call the new `ops/data-owner.sh`, which sets the owner of
  `data`, `data/backups`, `data/tailscale-pkgs` and `data/headscale/config` and
  leaves `data/postgres`, `data/caddy` and `data/headscale/lib` alone - those
  have their own uids inside their images. The backend says so plainly at startup
  when it cannot write to `/data`.
- **The installer checks out a release tag** instead of the tip of `main`, which
  carries commits between releases that have no images in the registry. It no
  longer wipes local changes in the install directory in silence - it stops and
  names them.
- **The offsite backup installs itself** when `/lib65/noderoost/offsite.env` is
  present, and reports a failed upload to the same channel as the panel's alerts
  (and once more when it works again). The failure used to be invisible: archives
  keep piling up on the server, the panel shows a fresh backup, everything looks
  fine.
- Slow IO is off the event loop: host info, the geo database and backups are read
  in threads, and the control-server probe for `/health` is cached.
- The node list refreshes on a timer like every other page.
- The guide for your own reverse proxy lists `/join/*` and `/ca/*` - without them
  nodes cannot join and the root certificate cannot be installed.
- `disable_check_updates: true` in the headscale example config, the landing
  image is pinned by digest, and CI now checks the version across four files and
  the agent release signature (`ops/check-consistency.py`).

## [0.19.0] - 2026-10-20

### Added

- **A node can be hidden while it is not needed.** The card menu has a "Hide: not
  needed for now" item (and a checkbox in the edit dialog). A hidden node moves to
  the "Hidden" section below the list, leaves the Total/Online/Offline counters
  and stops sending alerts - connectivity and access keep working as before. The
  section stays visible with its own counter: a parked node everyone forgot about
  is worse than a noisy one.

### Changed

- **A server that is switched off is now obvious.** Offline used to be a grey dot
  and a small "last seen 17 min ago" line, which does not read on a screen full of
  cards. The dot is red now, the card carries a red edge, the name turns red, and
  a "offline 17 min" badge sits next to it. The duplicate line is gone.

## [0.18.2] - 2026-10-20

### Security

- **PyJWT 2.13.0 -> 2.15.1.** The dependency check in CI had been red since a
  batch of advisories landed on 2.13.0. Most of them are about JWKS, public keys
  and mixed algorithm lists, and the panel uses none of that: its sign-in token
  is HS256 with the secret from `.env`. One did apply: a token with a deeply
  nested header made `jwt.decode` raise `RecursionError` instead of a JWT error,
  so such a request got a 500 and a traceback in the log instead of a plain 401.
  It is a 401 now. Tokens issued before the update stay valid, nobody has to
  sign in again.
- **source-map-js 1.2.1 -> 1.2.2** in the frontend build (it comes with Vite via
  postcss): a crafted source map could stall the build. It is used only while
  building, nothing of it reaches the browser.

## [0.18.1] - 2026-10-11

### Fixed

- **The panel explains what went wrong again, instead of "HTTP error 422".**
  Validation sends the reason as a list rather than a string, and that case was
  never unpacked: naming a node in Russian showed an error number instead of the
  text written for exactly this. The reason is now shown, and the enrollment
  dialog says up front that a node name is latin letters, digits and hyphens,
  offering a valid one in a single click: "corp o8 терминал" becomes
  `corp-o8-terminal`.
- **The "not picking up settings" alert no longer fires for machines that have
  no agent.** A state request by token was enough to count as one, and `curl`
  from a diagnostic can make that request - after which the panel treated the
  agent as alive and complained minutes later that it had gone quiet. That is
  what happened to a personal Windows machine, where the agent cannot run at all.
  The alert now covers only nodes that have APPLIED state at least once, and it
  calls a node what it is: a server or a device.

## [0.18.0] - 2026-10-11

### Changed

- **The "Exit node" checkbox is gone from the enrollment dialog.** At the minute
  of joining it is rarely known whether a server will become a gateway, and the
  node card already has it: the "Internet exit gateway" checkbox goes to the
  agent, which advertises the exit and makes ip_forward persistent itself. The
  enrollment script no longer touches either, and the card now says next to the
  checkbox that the agent applies it, with the command to install the agent -
  without it the node will not become a gateway. The dialog is down to a name and
  an operating system.

## [0.17.0] - 2026-10-11

### Changed

- **The "Mesh DNS" checkbox is gone: every node now resolves network names.** The
  choice existed because the panel used to hand its own resolvers to the nodes,
  and the mesh then took over a server whole DNS - a server with its own resolver
  quietly stopped seeing internal names. Network names have since been served by
  routes for their zones: a node asks the mesh for exactly its own names and its
  own resolver for everything else, so there is nothing left to turn off. The
  enrollment script no longer passes `--accept-dns=false` to anyone, and the agent
  brings nodes that had it set by hand back in line.
- **The guard moved to where the danger actually is** - the DNS section and its
  own-DNS-servers field. While that field is not empty the panel says plainly that
  every node hands its whole DNS to the mesh, and it asks for confirmation when
  servers are set there for the first time. The warning on the node card, along
  with its "Turn mesh DNS off" button, is gone: there is nothing to fix there.

## [0.16.4] - 2026-10-11

### Changed

- **The hint next to the "Mesh DNS" checkbox now explains the checkbox itself
  rather than the state already chosen.** The text used to flip with the
  checkbox and read as a description of the option: with the box clear it said
  the machine would keep its own DNS, so there was no way to tell what turning
  it on would do. The hint is now a single sentence about what the option does,
  and its second half follows the network settings: with no resolvers of its own
  in the DNS section only network names go to the mesh, with them the whole node
  DNS does. The node card says the same.

## [0.16.3] - 2026-09-29

### Changed

- **The default pinned Tailscale client version is 1.102.4** (was 1.98.8). This
  value goes into the enrollment scripts of a fresh panel install; on existing ones
  it lives in the settings and does not depend on this default.

## [0.16.2] - 2026-09-29

### Fixed

- **The panel treated anyone who fetched the state by token as an agent.** A
  request to that URL proves nothing - `curl` can make it - and on a live network
  the panel spent an hour showing an installed agent on a node that had none: a
  diagnostic request by the node's token looked like agent activity while "release"
  and "applied" sat empty next to it.
  An agent now counts as installed only once it has APPLIED the state and been in
  touch recently. And the "fetches but never applies" case is named outright: the
  panel says this is usually an agent from an older release and offers the
  reinstall command.

## [0.16.1] - 2026-09-29

### Fixed

- **A zone route took over other names in the same domain.** The routing shipped
  an hour earlier pointed at the name's DOMAIN: a record for `panel.example.com`
  sent all of `example.com` into the mesh, and neighbouring public names stopped
  resolving - on a live network `kervax.<domain>` fell off while `acontrol.<domain>`
  led inside. The same kind of mistake that was fixed in 0.14: taking more than was
  asked for.
  The route now depends on the domain. An invented one (`mesh`, `acme`) goes to
  the mesh whole - it does not exist on the internet, there is nothing to take away,
  and the next name in it needs no headscale restart. A real domain is routed name
  by name: `panel.example.com` leads inside, and everything else in that domain is
  still asked of the node's own resolver.

## [0.16.0] - 2026-09-29

### Added

- **Names inside the network work without taking a node's whole DNS.** Until now
  they resolved only where the mesh had taken DNS over completely - that is, at the
  price of a server with its own resolver no longer seeing the company's internal
  names. The panel now writes the zone route into headscale: for the name
  `nas.mesh` the config gets `dns.nameservers.split: {mesh: [100.100.100.100]}`, so
  a node asks the mesh about exactly its own zones and its own resolver about
  everything else.
  Checked on a live node: `nas.mesh` resolves to the node's address, `github.com`
  goes through the provider's resolver, there is no `~.` on tailscale0 and no NRPT
  rule for `.` on Windows.
  Editing the config costs a headscale restart, so the panel only touches it when
  the zone is genuinely new. A zone that went empty keeps its route: it is harmless
  (the mesh answers NXDOMAIN) and is cleaned up at the next DNS settings change.
  The "DNS servers" field is now described honestly as optional: it is only needed
  if you want to force your own resolver onto the nodes.

## [0.15.0] - 2026-09-29

### Added

- **The DNS choice is applied by the agent, not by a person on the node** (agent
  release 7). The "use mesh DNS" choice now travels in the node state next to the
  routes and the exit mode, and once a minute the agent brings the client in line:
  `tailscale set --accept-dns=...`. It used to be a command the administrator ran
  by hand on every server, and the first reconnect wiped it - the script calls
  `tailscale up --reset`. Now the setting lives where the rest of the node state
  lives and restores itself.
  The panel stays silent when it knows nothing about a node: an empty value is
  skipped by the agent and the client is left alone. Flipping someone else's
  settings quietly is exactly the trouble this was built against.
  The choice is made with a tick in the node card ("Use mesh DNS") and with the
  button in the warning itself; on a node with the agent the warning says so - it
  will be applied for you.

### Other

- Updated transitive frontend build dependencies (nanoid, postcss) after fresh
  advisories started failing `npm audit` in CI. No major upgrades were needed.

## [0.14.1] - 2026-09-29

### Fixed

- **The hijacked-DNS warning stayed silent where the hijack was real.** It keyed
  off the "use only these servers" tick, and on a live network that tick was not
  set - yet DNS still went to the mesh in full: the Tailscale client takes the
  resolvers configured in the panel as its primary ones, and the tick only drops
  the system resolver from the fallbacks as well. The panel now warns whenever
  resolvers are set at all. The explanation of the setting in the DNS section was
  corrected the same way: it used to imply that nothing happens without the tick.

## [0.14.0] - 2026-09-29

### Fixed

- **A joined server quietly lost sight of its own DNS.** With "use only these
  servers" enabled, the Tailscale client takes over all of a node's DNS, not just
  the network names: on Linux that is `~.` on tailscale0, on Windows an NRPT rule
  for every name. A server with its own resolver (corporate split-horizon, cloud,
  local) started getting the public addresses of internal services after joining,
  and where the panel's resolvers were unreachable from its network it lost
  resolution entirely. The server itself stays up - only what travels by internal
  names breaks, such as mail, LDAP and internal APIs - so this goes unnoticed for
  a long time.
  Joining now offers a "Mesh DNS" choice: off by default on Linux (the script
  passes `--accept-dns=false`), on for personal machines. The choice is remembered
  and applied again on reconnect - without that it would be lost every time, since
  the script calls `tailscale up --reset` and returns the client to its defaults.
  For nodes joined earlier the panel cannot see any of this: headscale does not
  hand out client settings. So it flags the server's card while "use only these
  servers" is on, shows the command, and remembers an "already done" answer.
  The explanation of the setting itself was rewritten too: it used to talk about
  "internal names the previous resolver knew", which did not say that the whole
  DNS is taken over.

### Other

- The Windows instructions now say to run the enrollment script as a command
  instead of saving it to a file: PowerShell 5.1 reads a `.ps1` without a BOM as
  ANSI and breaks on the first non-ASCII line. The `irm ... | iex` path was
  verified on a live machine - the script arrives as charset=utf-8 and parses
  cleanly.

## [0.13.0] — 2026-08-06

### Added

- **The CA certificate installs with one command instead of a set of directions.**
  The card used to explain where to go on Windows, what to look for on macOS and
  which command refreshes the store on Linux — that is, the work a panel exists to
  remove. Now there are two lines:

      irm https://<hs-domain>/ca/install.ps1 | iex          (admin PowerShell)
      curl -fsSL https://<hs-domain>/ca/install.sh | sudo sh

  The script removes the panel's previous certificate (a reissue does not revoke
  the old one, and dead ones would pile up), installs the current one — Windows,
  Linux and macOS, detecting the system itself — and prints the fingerprint so
  there is something to compare against. The file itself is there too:
  `https://<hs-domain>/ca/noderoost-ca.crt`.
  Only Android and iOS are left to directions: they cannot be scripted.
  The links are public on purpose: the CA certificate already sits on every node,
  it carries no internal names (it merely forbids the public domains), and it is
  installed by someone with administrator rights — a reachable link grants nobody
  anything.

## [0.12.1] — 2026-08-06

### Changed

- **"Root certificate" is now "Certificate authority (CA)".** The word "root" is
  clear to someone who already knows how a PKI is put together, and the card is
  there for everyone else. A line under the heading now says what the thing is: it
  signs the certificates for names inside the network, and its own certificate has
  to be installed on your devices. "Download" became "Download the certificate",
  and the tick reads "install the certificate on nodes automatically" (agent
  release 6 — the node-side messages were renamed with it).

### Fixed

- **The "Edit node" dialog fell apart: the "Admin" label on one line, its tick
  underneath, hard to hit.** The `.field-row` class was declared TWICE in the
  stylesheet and the second declaration won — a 200-pixel grid that pulled the
  label and the tick into separate cells. The dead declaration is gone, and a tick
  row is now the same everywhere: tick on the left, label on the right, the whole
  row clickable rather than an 18×18 square.

## [0.12.0] — 2026-08-06

### Added

- **Joining a machine is one command.** The script sits behind a link on the
  control-server domain, and the panel shows a single line like
  `irm https://hs.example.com/join/<token> | iex` (for Linux and macOS,
  `curl -fsSL … | sudo sh`). The script itself is still there, under a disclosure,
  for anyone who would rather read it first.
  This is not about looks. The script is pasted into a console as a whole, and the
  console executes pasted text **line by line**: a failure in the middle does not
  stop the rest, and the person gets a cascade of secondary errors instead of the
  cause — which is exactly what happened on a real Windows machine. A command runs
  as one unit. It also keeps the one-time key out of the clipboard and out of shell
  history: only the address is left there.
  The link lives as long as the key inside it (an hour) and is exactly as secret;
  it is served by the same public surface as the agent state, under the same
  per-source rate limit.

## [0.11.1] — 2026-08-06

### Fixed

- **The Windows enrollment script stayed silent about a failed install and then
  spewed secondary errors.** The Tailscale installer ran without checking its exit
  code, and the script is pasted into the console as a whole — PowerShell executes
  pasted text line by line, so a failure in the middle did not stop the rest. On a
  real machine it looked like this: the MSI did not install (administrator rights
  were missing), and the person saw "tailscale.exe is not recognized", then
  "connection not confirmed" — and not a word about the actual cause.
  Now: the whole script is one `& { … }` block, so the first error aborts
  everything; rights are checked before the install and explained in words;
  msiexec's exit code is checked, common codes (1603, 1618, 1625) are translated
  into plain language, and a verbose log lands in
  `%TEMP%\noderoost-tailscale-install.log`; the downloaded file is matched against
  the MSI signature (an error page instead of an installer no longer passes); and
  the path to `tailscale.exe` is searched for rather than guessed (on 32-bit
  PowerShell `$env:ProgramFiles` points elsewhere).
- **Earlier panel roots are removed before the new one is installed** (Windows and
  macOS). A reissued root does not revoke the old one, and dead "NodeRoost internal
  CA" entries would pile up in the store while the machine still trusted them.

## [0.11.0] — 2026-08-06

### Changed

- **The root is constrained by exclusion rather than permission — and a new project
  now needs nothing.** The permit-list is baked into the root, so every new project
  meant issuing a new root and visiting every laptop and phone with it. That is
  exactly the work a panel exists to remove. It is the other way round now: every
  top-level domain that really exists on the internet (the IANA root zone, 1438 of
  them, `backend/app/data/public_tlds.txt`) and every IP address are forbidden to the
  root; everything else is free. A new project's domain does not exist on the
  internet, so it is not forbidden, and `grafana.newproj` gets its certificate
  immediately, with nothing done to the root.
  The protection did not weaken — it got more honest: a compromised panel still
  cannot mint a certificate for a bank or a mail service, and a leaf for
  `www.google.com` is rejected with "excluded subtree violation" by every client that
  enforces constraints (checked with `openssl verify`). The flip side is stated
  plainly: a name in a REAL domain (`nas.example.com`) will not be signed either.
  The list is refreshed with `python ops/build-tlds.py`. Roots from earlier versions
  keep working with their permit-list, and the panel offers to issue a new one.
- **The root no longer travels inside the certificate file.** It weighs a couple of
  dozen kilobytes (it carries the whole list of forbidden domains), and there is no
  point sending that in every handshake: a client that has the root installed does
  not need it in the chain.
- **Only the lifetime is left in the card.** The domains field is gone — the panel
  does not need to be told about them. In its place: "Signs: any internal name except
  1438 public domains", and a name in a real domain is flagged in advance.

## [0.10.0] — 2026-08-06

### Changed

- **The domains are yours to invent, and the panel now asks to add them.** A name
  like `loki.lab` or `portainer-dev.acme` could always be created, but it
  silently got no certificate: the root may sign only the domains it lists, and
  adding one means issuing a new root — something you had to guess by opening
  "Configure". The panel now works the domains out itself and, as soon as a ticked
  name falls outside them, says in the DNS section which domain is not allowed and
  what follows from that, with a button that adds it to the list. Any domain works:
  there is no public DNS involved here, so whether the domain is "real" is beside
  the point.
- **The root lives 20 years instead of 10.** It is installed by hand on every
  laptop and phone; ten years was not security but a promise to walk around all the
  machines again.

## [0.9.1] — 2026-08-06

### Fixed

- **The collector cycle had been dying halfway through since 0.5.1.** It called
  `certs.forget` without importing it, so every pass raised `NameError` on that
  line. Metrics, node-down and key-expiry alerts and the internal-name file came
  before it and worked; everything after it never ran at all: auto-approving routes
  requested in the panel, pruning spent one-time keys, and ACL self-healing (a
  policy rebuild when the set of nodes changed outside the panel). From outside it
  did not look like breakage, just like those things not happening. Found while
  shipping this release — the traceback had been in the log every minute with
  nobody reading it.
  The test now holds the whole pass rather than its individual pieces: remove the
  import and it fails.

## [0.9.0] — 2026-08-06

### Changed

- **Let's Encrypt is gone; certificates come from the panel's own CA only.** It
  arrived here as the familiar answer to "what about https", but for a name that
  does not and should not exist in public DNS a public CA cannot work by
  construction: getting a certificate meant publishing a wildcard record, keeping
  port 80 open and handing the name to CT logs — publishing exactly what you set out
  not to publish. The own CA needs none of that, and keeping both paths around for
  the sake of the unused one doubles the settings and the explanations. Removed: the
  ACME client, the per-name issuer choice, `NODEROOST_CERT_DOMAIN` and its block in
  the reverse proxy, the public `/.well-known/acme-challenge/` endpoint, the
  after-failure pause (it existed for LE's limits) and the `retry_after` column.
- **The root's validity and domains are set in the panel.** The lifetime used to be
  hardcoded (10 years) and the domains changed through a button you had to guess
  existed. The "Root certificate" card now has "Configure": domains as a
  comma-separated list and the lifetime in years (1–30), both applied by one reissue.
- **The root card stopped being a wall of text.** Three paragraphs that showed
  neither the domains nor where to change them collapsed into four lines: the
  auto-install tick, the domains, the expiry and the fingerprint. The per-OS install
  instructions moved under a disclosure, and the tick itself now sits on one line —
  the global label style used to stretch the checkbox to full width, leaving it
  hanging in the middle of the card for no reason.

## [0.8.0] — 2026-08-06

### Added

- **The panel hands out its CA root itself, and that root is constrained to your
  zones** (agent release 5). A certificate for an internal name solved half the
  problem: the name opened over https, and every browser and every `curl` complained
  until the root was installed by hand — on every machine, including the ones joined
  five minutes ago. Now a server receives the root inside its enrollment script, and a
  node running the agent puts it into the system trust store and keeps the right one
  there: the state carries the fingerprint, the node fetches the file by it and checks
  what it got. Clearing "install the root on nodes automatically" removes it again, and
  so does removing the agent — trust switched off has to disappear, not merely stop
  being refreshed.
  Handing every machine a root that can sign anything would have been worse than the
  disease: whoever took the panel could mint a certificate for any public domain and
  our own machines would believe it. So the root carries X.509 name constraints — it
  may sign only the listed zones (`mesh`, `lan`, `int.example.com`) and never an IP
  address. The first zone comes from the first name; the list changes with "Reissue the
  root", which is also what you press for a name in a new zone. Reissuing is named for
  what it is: the panel reorders the names' certificates itself, but on laptops and
  phones the old root has to be replaced by hand.
  Roots created earlier carry no constraints — they are worth reissuing.

### Other

- Clarified in `.env.example` that the built-in CA needs no domain:
  `NODEROOST_CERT_DOMAIN` was described as the switch for certificates in
  general, which predates the built-in CA - that one needs neither a domain nor
  public DNS, and an empty setting does not stand in its way.

## [0.7.1] — 2026-08-06

### Security

- **A certificate name from the panel could have escaped its directory** (agent
  release 4). The agent wrote `/etc/noderoost/certs/<name>.crt` with the name taken
  from the panel and checked by nobody on the node — so a panel in the wrong hands
  could have sent `../../ssl/certs/ca-certificates` and had the agent overwrite the
  machine's trust store as root, which hands over the machine. That contradicted the
  rule the rest of the agent follows: what the panel says is applied, never trusted.
  The node now accepts only what can be a DNS name — no slashes, no `..`, nothing
  outside `a-z0-9.-`.
- **A CSR was read into memory whole, however large it was.** The body arrives from
  another machine; a node (or whoever reached its token) could have sent a gigabyte
  and spent the panel's memory on one request. It is capped at 16 KB — a CSR is two.
- **Repeated requests could burn the Let's Encrypt weekly limit for the whole
  domain,** taking other names down with them: every CSR started a fresh order, even
  with a valid certificate already issued. While one is valid and not due for
  renewal, the panel returns it instead of ordering again. A CSR whose signature does
  not check out is refused on the spot rather than sent upstream.

## [0.7.0] — 2026-08-06

### Added

- **The panel can be its own certificate authority.** Let's Encrypt only signs names
  that exist in public DNS, and publishes every one of them in the transparency logs —
  so a service nobody outside should know about is exactly the thing it cannot serve.
  Each name now picks its issuer: Let's Encrypt as before, or the panel's own CA. The
  latter asks for no domain, no DNS record, no open port and no internet at all; the
  name can be `nas.mesh` or `router.lan`, issuing is instant, and nothing about it
  leaves the network. The root is created with the first such name; the panel hands it
  out as a file and shows its fingerprint, because installing a root certificate you
  cannot check is not much better than not checking certificates at all.
  The certificate's private key still never leaves the node — the panel signs the CSR
  it is sent, exactly as it does with Let's Encrypt — and renewal is the same
  machinery, a month before expiry. What the CA does cost is stated plainly in
  SECURITY.md: its own key lives in the panel's database, so whoever holds the panel
  can mint a certificate for any internal name. That is the trade for not needing a
  public domain, and where it is too steep, Let's Encrypt remains one dropdown away.

## [0.6.2] — 2026-08-06

### Fixed

- **An update was cleared before it could happen** (agent release 3). The request
  travelled in the state the agent compares and hashes, so it counted as a change:
  the agent applied the state, reported that it had, and the panel took the report as
  proof the update was done and dropped the request — while the node still ran the
  old release. Found by pressing the button on a live node and watching nothing
  happen. The request is now outside the compared state, the agent reports its
  release number alongside, and the panel clears the request only when that number
  reaches the one it asked for. A refused update no longer retries every minute
  either — the reason it was refused does not disappear on its own.

## [0.6.1] — 2026-08-06

### Changed

- **The certificate hook is told which names changed** (agent release 2). It used to
  be called with nothing at all, so the only thing a node could do on a renewal was
  reload everything that might be involved — work and risk out of proportion to one
  renewed name.

## [0.6.0] — 2026-08-06

### Added

- **Agent releases are signed, and a node installs nothing else.** Updating the
  agent means running a script as root on somebody's machine, so the question is not
  whether it is convenient but who is allowed to author it. The answer now is: not
  the panel. A release is signed on the maintainer's machine with a key that never
  touches the panel's host; the panel only hands out the manifest, the signature and
  the script. The node verifies the signature against the public key baked into it
  when a human first ran the install, checks the sha256 of what it received, and
  refuses any release not newer than its own — so a panel in the wrong hands can
  withhold an update or offer an old signed one, but cannot write one.
  The update itself is asked for by a person: the node's card says the agent is from
  an earlier release and offers a button. Shipping a new panel no longer runs
  anything anywhere on its own, and the `NODEROOST_AGENT_SELF_UPDATE` switch from the
  previous release is gone — there is nothing left for it to guard.
  `agent-signing/` carries the tooling: `keygen.py` for the key pair, `protect_key.py`
  to close it with a passphrase, `release.py` to sign the current script. It signs
  the very text the panel serves, taken from the panel's own code rather than a
  second copy, because two copies of one script drift apart and then the signed one
  is not the one that runs.

## [0.5.2] — 2026-08-06

### Security

- **Agent self-update is off unless you switch it on.** Shipped a release earlier the
  same day, it quietly moved a boundary: until then the agent only ever ran a fixed
  set of commands, so a compromised panel could rearrange a node's networking but not
  run code on it. Self-update makes the panel able to hand every node a script that
  runs as root within a minute — which is exactly the reason the certificate reload
  hook is a file the node's own administrator writes rather than a command from the
  panel. It now takes `NODEROOST_AGENT_SELF_UPDATE=1` in the panel's `.env` — not the
  database, so the panel cannot grant itself the privilege. Off, the panel still says
  a node's agent is out of date and offers the command; a human runs it.

## [0.5.1] — 2026-08-06

### Added

- **The agent updates itself, and the panel says when it has not.** The agent is a
  script that lives on the node, so a machine set up in July knew exactly what July
  knew — a name given a certificate in the panel simply sat there, because that
  node's agent had never heard of certificates. Nothing said so: it looked like
  "ticked it, nothing happened". The state now carries the version of the script the
  panel would install, an agent whose own version differs reinstalls itself (once an
  hour at most, so a version that refuses to match cannot turn into a loop), and the
  version travels back with the applied-state report — so the panel can say plainly
  that a node runs an agent from an earlier release, and offer the one command that
  fixes it.

### Fixed

- **A certificate outlived the name it belonged to.** Names are dropped along with a
  deleted node, not only by editing the list, and the certificate row stayed behind —
  showing the administrator something nothing refers to any more.

## [0.5.0] — 2026-08-04

### Added

- **The panel issues certificates for names inside the network.** A name that leads
  inside is only half the way to opening a service over https: the certificate is the
  other half, and the usual road to one runs into the name not facing the world —
  Let's Encrypt has nowhere to come and check. The panel closes that: one DNS record,
  once (`*.int.example.com` at the panel's address), a tick next to the name, and a
  minute later the service has a real certificate that renews itself. No DNS-provider
  API keys, no plugins built into the proxy — the way most guides tell you to do it —
  so it works the same for whoever's DNS hosting has no API at all.
  **The private key is generated on the node and never leaves it:** only a request to
  sign travels up, so the panel has nothing to lose if it is broken into. The agent
  writes the files and runs a hook the node's own admin left there — the panel sends
  no commands to execute.
  A node can only ask for names the panel assigned to it; without that check, whoever
  owned any node could issue certificates for other people's names on the network.
  A failed attempt waits fifteen minutes before the next one: Let's Encrypt counts
  five failed checks an hour per name, and an agent asking every minute would burn
  that in five.

## [0.4.2] — 2026-08-04

### Changed

- **The section is called DNS, and everything about DNS lives in it.** Naming it
  after the names alone left the panel with two places about DNS — a section for
  names and a card in Settings for the resolvers and MagicDNS — with nothing to
  say which held what. MagicDNS, the base domain and the resolvers moved in as the
  second block of the section, below the names; Settings keeps the API keys, the
  Tailscale client, DERP and the mesh address range.
- **The list of names reads as a table.** Rows were a wrapping flex line — every
  row a different width, the address landing somewhere new each time. Columns line
  up now, under headings, with the arrow from a name to its node, the mesh address
  as a chip, and a plain × instead of a "Remove" button. A switched-off name says
  where it leads instead of showing an address it no longer hands out.

## [0.4.1] — 2026-08-04

### Changed

- **Names inside the network are a section of their own now.** They arrived as a
  card at the bottom of Settings, between the DNS block and the mesh address range
  — technical company for something that is really about how machines on the
  network find each other, and three scrolls away from anyone looking for it. The
  section sits in the top navigation next to Access and Routing, with room for what
  the thing does and an empty state that says what to put there.

## [0.4.0] — 2026-08-04

### Added

- **A name can be switched between leading inside the network and leading out,
  without losing the record.** Handing a name out is the whole of it: once a name
  points at an address on the network, that is where every machine on the network
  goes. The tick in front of each record turns that off — the record stays, the
  nodes stop being told about it, and the name leads where it does for everyone
  else. Switching takes effect in seconds and does not restart headscale. It is
  network-wide by nature: headscale hands DNS to the whole tailnet, not machine by
  machine, and the panel says so rather than pretending otherwise.

### Fixed

- **A service behind Docker never saw the address of the machine that came in
  over the network, and nothing said why.** Tailscale replaces the sender's address
  on traffic it forwards onward — into a container, into the LAN behind the node —
  so a service that decides who may come in by address turned its own people away:
  the connection and TLS went through and the request was cut off, which the browser
  reports as `ERR_HTTP2_PROTOCOL_ERROR` and curl as an empty reply. The install
  guide now names that symptom, the cause and the one command that fixes it.

## [0.3.1] — 2026-08-04

### Fixed

- **The path to the file of names was written under the wrong heading.** ruamel
  appends a new key at the end of its block, and the end of the block is already
  past the comment introducing the next section — so the line read as part of a
  section it has nothing to do with, and editing that section would have carried it
  off. It goes first in the DNS block now. Valid YAML either way; this is about the
  person who opens the file.

## [0.3.0] — 2026-08-04

### Added

- **A name can now lead inside the network.** A service closed behind an address
  allowlist is already reachable over the mesh by its address — but not by its
  name: DNS hands out the public address, so the browser goes around the world and
  is turned away at the front door. The panel now gives the nodes a *name →
  address on the network* record. Public DNS is left alone: from outside the name
  leads where it always did, and only machines on the network see the difference.
  A record points at a node, not at the address that node happens to have today,
  so reconnecting or deleting a machine can never leave a name aimed at a
  stranger. headscale picks the file up without restarting — the very first name
  is the one exception, since its path has to be written into the config once.
  A name that would take the control server itself inside the network is refused:
  that one cannot be undone, as the nodes would learn of the undoing from the very
  server they had just lost.

### Changed

- **A backup now carries the file of names.** Not to keep the names safe — those
  live in the panel's database — but because a restored `config.yaml` pointing at a
  file the host does not have stops headscale from starting at all. Restoring an
  older archive, whose config already knew the path, creates an empty one.

## [0.2.14] — 2026-08-01

### Changed

- **The "agent gone quiet" alert now reads like something a person can act on.** It
  said "the agent on node «24» has been quiet for over 10 min — routes from the panel
  no longer reach it", which means nothing to whoever picks up the phone. It now
  names the server, says it is still online while its agent is not, how long it has
  been quiet, what will not take effect until it returns, what still works, and the
  one command to run on the machine.

## [0.2.13] — 2026-07-31

### Fixed

- **The restore tool could not unpack anything, and had not been able to since
  0.2.5.** The line that extracts the archive was rewritten then to give a damaged
  file a readable message, and its line continuation collapsed into a stray `n`
  argument — so `tar` failed on every archive, sound or not. The check made at the
  time only covered the corrupt-file path, which passed for the wrong reason. A test
  now reads that line back and refuses a collapsed continuation.
- **A machine could not be moved here from another control server.** Tailscale
  refuses to change the login server without `--force-reauth`, so the join command
  died on its own English one-liner — the ordinary case of moving a server between
  panels or in from another tailnet. The script recognises that refusal, says what
  it is doing and asks again with the flag.

## [0.2.12] — 2026-07-31

### Security

- **A backup archive is the network, and nothing said so.** It carries the
  second-factor secret in the clear, the admin's password hash, the node agents'
  tokens, headscale's database and its private keys — enough to generate the 2FA
  codes, work on the hash offline and stand up a control server with that identity.
  The panel, the install guide and SECURITY.md now say it plainly, and archives are
  written `0600` rather than `0644`: the directory is closed, but the file outlives
  the directory once it is downloaded or copied away.

### Fixed

- **Setting a node's routes left no trace in the audit log.** It decides what that
  machine announces to the whole network — a subnet behind it, a way out to the
  internet — and it was the only edit in the panel that went unrecorded. Starting a
  two-factor setup is written down now as well.

## [0.2.11] — 2026-07-31

### Fixed

- **An access rule that could never work was accepted and quietly dropped.** The
  policy builder discards rules aimed at a device, at a role a device wears, or from
  a node to itself — the first two would break the isolation of personal machines,
  the third means nothing. That filter is right and stays; what was wrong is that
  the panel answered 200 and kept the rule in its list, so the administrator saw
  access granted that the network never had. Such a rule is refused now, with the
  reason.

## [0.2.10] — 2026-07-31

### Fixed

- **A hung headscale reported itself as nothing at all.** A control server that has
  stopped answering — rather than crashed — is its most common failure, and httpx
  leaves a timeout with an empty message, so what reached the admin was "headscale
  unavailable: ", a colon with nothing after it. It now says how long it waited.

## [0.2.9] — 2026-07-31

### Fixed

- **The agent switched a node's VPN back on behind its owner.** Its systemd unit
  *wanted* `tailscaled`, so every time the timer fired systemd started the daemon
  again: an admin who stopped Tailscale on their own machine found it running a
  minute later with nothing to explain it. The ordering stays, the starting does
  not, and an agent that finds the daemon stopped now leaves quietly instead of
  failing once a minute.
- **A request field that does not exist was accepted in silence.** pydantic drops
  unknown fields by default, so a typo answered 200 and changed nothing —
  `node_offline_minutes`, a field this panel has never had, was accepted for days
  of testing. Request bodies now name the field they did not recognise.

## [0.2.8] — 2026-07-31

### Added

- **A way back in for a locked-out administrator.** Losing both the password and the
  second factor left no path anyone could find: the break-glass switch has been in
  `.env` since the first release and nothing mentioned it. The troubleshooting
  section walks through it, and SECURITY.md states what it means — whoever can edit
  `.env` owns the panel, so that file and the host under it are the trust boundary.

### Fixed

- **A rejected key was reported as a dead headscale.** With the panel's API key
  expired or revoked, headscale is alive and answering 401: what it needs is a new
  key, not a restart. The panel said "headscale unavailable" either way and sent the
  admin to fix a service that was working.

## [0.2.7] — 2026-07-31

### Fixed

- **A panel upgraded from 0.1.x could not apply DNS changes.** Editing DNS writes
  the config and asks the host helper to restart headscale, and 0.1.x had no such
  helper — so the request sat there while the panel said the restart was under way
  and the change never took effect. `ops/update.sh` installs the helpers wherever
  they are missing, and the panel reports a restart still pending instead of
  claiming one that never happened.
- **A node whose panel record was deleted filled its journal with curl.** Its agent
  kept polling an address answering 404, logging `curl: (22) The requested URL
  returned error: 404` once a minute — a line that says neither what happened nor
  what to do. It now says the panel no longer knows this node and gives the command
  that removes the agent.
- The join script read the machine's own view of itself the instant after
  registering, when it still held the previous name and address, and announced the
  address the node had a second ago.

## [0.2.6] — 2026-07-31

### Changed

- **English is now the repository's primary language.** The reasons, the goals and
  the use cases from the site moved into [docs/why.md](docs/why.md), this changelog
  is in English with the Russian one alongside it in
  [CHANGELOG.ru.md](CHANGELOG.ru.md), and the CI step names people read on the
  Actions tab are no longer Russian.

### Fixed

- **The join command reported success when nothing had happened.** On a machine
  already on the network `tailscale up` returns 0 whatever key it is handed — it does
  not need one — so running the command after its key had expired printed "node
  connected" while the panel gained nothing. The script now reads back the name the
  control server gave and says either that, or that the machine was already here
  under another name.
- **The by-hand install broke on its third command.** It redirects the headscale
  config into a directory a fresh clone does not have. The two-phase start it
  described was fiction as well: bringing up the frontend brings the backend with it.
- Seven strings in the interface still fell back to Russian for an English reader.

## [0.2.5] — 2026-07-31

### Fixed

- **A node whose key had expired was shown as online.** headscale keeps the flag set
  long after it has itself dropped the machine: the node said "Logged out" while the
  panel showed it green, and the "server is down" alert never fired because to it the
  node was still alive. A node with an expired key cannot be connected at all, and
  the panel now says so.
- **Turning off "exit gateway" left the links behind.** Devices kept pointing at it:
  the card still said "goes out through web-fra" while the grant was already gone,
  and a device set to send all its traffic that way went on doing so — into a node
  the policy no longer lets out to the internet, so it simply lost the internet.
  Ticking the box again silently handed the old permissions back.
- **A node's own card did not show a working route as working.** headscale answers a
  single-node request with `subnetRoutes` empty, while the same field is filled in
  the list. The panel now works out what is in force itself: approved *and*
  announced.
- **The panel offered an IPv6 address no rule of its own covers.** Copying it from
  the card and connecting was refused while the panel still showed the access as
  granted. Only the address the rules cover is shown.
- **A failed manual backup answered with a bare "500 Internal Server Error"** — no
  disk space, no directory, no reason. The cause is named now, as it already was in
  the scheduled backup's alert.
- `ops/restore.sh` met a damaged file with gzip's complaint about stdin instead of a
  plain "this does not read as a backup archive". The panel was never at risk — the
  check runs before anything is stopped.

## [0.2.4] — 2026-07-31

### Fixed

- **A node could take over another node's name.** MagicDNS does not distinguish case,
  headscale does: `WEB-FRA` next to an existing `web-fra` passed the uniqueness
  check, after which both names resolved to the *other* machine — addressing a server
  by name quietly reached a different one. A node's name is now a single lowercase
  DNS label, and collisions are checked case-insensitively.
- **Naming DNS servers quietly hijacked DNS on every node.** `override_local_dns` was
  switched on together with the list, so a server stopped seeing the internal names
  its previous resolver knew. It is a separate checkbox now, off by default.
- **A direction could be aimed at an address every machine has of its own.**
  `127.0.0.1` is the machine asking; `169.254.169.254` is the cloud metadata service
  that hands out account credentials — traffic to both was routed through another
  node. Those are refused now, on the address typed in and on whatever a domain
  resolves to later.
- **The panel and the network could disagree for a minute.** Two simultaneous rule
  edits interleaved as save-A, save-B, push-B, push-A: one set listed, another in
  force, until the next self-heal. Saving and pushing now happen under one lock.
- **A hand-written policy was accepted and then vanished.** `PUT /api/policy`
  answered 200 while the self-heal pass put the panel's own version back a minute
  later. The endpoint refuses now and says where the rules live.
- **The code that switched two-factor on still opened the panel** for the rest of its
  half-minute: enabling and disabling 2FA only checked the code, unlike signing in.
- Names with a dot or an underscore, and roles typed in capitals, were accepted by
  the panel and refused by headscale — the admin got a 502 carrying its internals.
- Ports `0`, `70000` and ranges written backwards reached headscale, which then
  rejected the whole policy, along with every later push, while the bad rule sat in
  the panel.

## [0.2.3] — 2026-07-30

### Fixed

- **The panel answered 502 after an update.** nginx resolved the backend's name once
  at startup and held that address: a rebuilt backend came up on a new container IP,
  and the panel — along with the node agents — stayed silent until somebody thought
  to restart the frontend too.
- **Updating did not update.** `git pull && docker compose pull && up -d` ran without
  a single error and left the old build in place: image tags come from
  `NODEROOST_VERSION` in `.env`, which git never touches. `ops/update.sh` carries the
  release version across, builds locally when a registry image is missing, and
  refreshes the host helpers.
- **Reconnecting a node took its access away.** Rules refer to a node id and a
  reconnect issues a new one: the rule stayed in the list and stopped working. Rules,
  routing directions and the agent's own settings now follow the node.
- **A deleted node left traces.** Its rules stayed in the list, reading as working
  access, and its agent record had the panel calling for help about a node that no
  longer existed. Both go with the node now; a rule pointing at a node deleted
  outside the panel is labelled as such.
- **Restoring onto another machine left the panel without headscale.** The archive
  carries headscale's database with its own list of keys, while the panel's key lives
  in `.env` — on a new machine that key was its own, and the restored panel showed
  "headscale: down". `ops/restore.sh` checks the key and issues a new one when
  needed.
- **The panel's watchdog called for help about a healthy panel.** It is installed in
  `/lib65`, outside the application directory, so working the root out from its own
  location led it away from the heartbeat file. The installer writes the real path in
  and now installs the watchdog and its cron entry itself.
- **A machine already on the network joined into nowhere.** headscale recognises it
  by key and creates no second record — the wizard reported success while the list
  did not change. The record is renamed to the name that was asked for, and the
  wizard says whose record it took over.
- The key-expiry alert truncated the remainder: forty minutes before a key died it
  said "in 0 days".
- The scripts in `ops/` shipped without the executable bit, although the guide calls
  them by path.

## [0.2.2] — 2026-07-30

### Fixed

- **Reconnecting a node wiped its settings in the panel.** "Reconnect" creates the
  node again with a new id, while the panel's notes (type, admin flag, description,
  group, "no alerts", exit gateway) are keyed by that id — the machine came back
  blank and the access to it stopped working. Notes are now stashed by name and
  returned once the node is connected.

## [0.2.1] — 2026-07-30

### Fixed

- **Restoring from a backup did not work after a scripted install.** The scripts in
  `ops/` assumed the panel lived in `/app/noderoost` while the installer puts it in
  `/opt/noderoost` — `ops/restore.sh` died on its first line. The application root is
  derived from the script's own location now.
- The panel reported version 0.1.0 on a 0.2.0 install: the version string lives in
  three places and only the image tag had been moved.

## [0.2.0] — 2026-07-30

### Added

- **One-command install** — `ops/install.sh`: installs Docker, generates the secrets,
  brings up the panel, headscale and Caddy with automatic certificates, creates the
  API key, optionally configures ufw and the host helpers. Guides:
  [docs/install.md](docs/install.md) and [docs/install.ru.md](docs/install.ru.md).
- **Caddy included** (`compose.tls.yml` + `deploy/Caddyfile`): Let's Encrypt TLS, an
  address allowlist for the panel, headscale's management API not exposed. An
  external reverse proxy is no longer required.
- **A country flag next to a node's name.** The country is resolved from the node's
  public address (which the panel already read from headscale's database) **offline**,
  against `backend/app/data/geoip.csv.gz` — DB-IP IP-to-Country Lite (CC BY 4.0).
  Refresh with `python ops/build-geoip.py`. RIR data will not do: it gives the country
  of whoever owns the range, not where the address is.
- A downed-server alert now links **straight to that node's card** rather than the
  front page; the icon for it is 🔥.

### Fixed

- **An exit gateway could not be switched off, nor the last role removed**: headscale
  0.29 refuses to strip a node's last tag and the panel answered 502. An empty tag
  list is replaced by a marker tag, which is not shown among the roles.
- **Editing DNS could take the control server down.** Clearing the list of DNS servers
  left `override_local_dns: true`, which headscale will not start with — the container
  went into a restart loop. The flag now follows the state of the list.
- **Joining and reconnecting failed** on a machine where Tailscale had already been
  configured (`--exit-node-allow-lan-access` after using a gateway, for instance):
  `tailscale up` refuses to change settings unless every non-default flag is
  restated. The join scripts pass `--reset`.
- **The "exit gateway" checkbox ignored a node's stored type**: a server marked by
  hand but carrying no tags or routes was auto-detected as a device, and the panel
  refused to make it a gateway.
- Responses to node changes came back without client data — the interface redrew the
  card and lost the OS, the address and the country flag until the list refreshed.

## [0.1.0] — 2026-07-28

First public release.

### Nodes

- Split into servers and personal devices; devices are isolated from one another and
  are never a rule's destination (enforced in the policy engine, not in the UI).
- Joining a node: a single-use pre-auth key and a ready command for Linux, Windows,
  macOS and Android; a local mirror of the Tailscale binaries with sha256
  verification.
- Reconnect keeping the name, grouping by organisation and project, descriptions, and
  "send no alerts" per node.

### Access

- *Who → where → on which port* rules instead of hand-edited HuJSON: granted by
  clicking, to several sources at once or from inside a node's page.
- Roles (headscale tags) as groups of servers; an admin device with access to every
  server.
- The policy is assembled and pushed to headscale automatically and rolled back if it
  is refused; a self-heal pass compares the policy in force with the expected one.

### Network

- Directions — *these nodes reach that address through this node* — with domains
  re-resolved automatically.
- Internet egress through chosen gateways: a per-device set of allowed exit nodes
  (`via` grants) and a forced tunnel for a single node, which stays reachable on its
  public IP.
- An agent on the node (POSIX sh + a systemd timer): applies the routes and the exit
  flag from the panel and reports the hash of what it applied.

### Operations

- Backups: a consistent snapshot of headscale's database and the panel's settings, a
  self-test of the archive, scheduled backups with retention, a restore procedure and
  an offsite copy.
- Monitoring: uptime history, Telegram and webhook alerts (server down, key expiring,
  agent gone quiet), the panel's own self-check and a host watchdog.
- Settings: headscale API keys, DNS/MagicDNS and mesh range editing, a pinned
  Tailscale client version, an audit log and diagnostics.

### Security

- Sign-in: JWT with token versioning, TOTP two-factor with replay protection, attempt
  limits, an audit log; the panel will not start with a weak secret or the default
  password.
- Every tag is owned by an empty group, so no node can apply one to itself.
- A node's class and its tags follow only what the administrator approved.
- Routes and direction addresses are checked for reaching into the mesh and for being
  too wide; approvals are withdrawn along with the intent behind them.
- SSRF protection on alert addresses, anti-traversal on backup downloads, a strict CSP
  and security headers on the frontend.
- Built from a hash-verified dependency lock, with base images pinned by digest.
