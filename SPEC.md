# Raid Bot: Final Spec

Status: built. Hosting will be decided next. Every command is explained in COMMANDS.txt.

## Setup

- Written in Python, data stored in a local SQLite database.
- Secrets come only from environment variables, never from files in the repo:
  - `TELEGRAM_BOT_TOKEN` (required). If missing, the bot stops with "TELEGRAM_BOT_TOKEN is not set".
  - `X_BEARER_TOKEN` (optional until the X plan is confirmed). If missing, the bot runs normally but raid tracking is switched off and admins are told so.
- `.env` is in `.gitignore`. Tokens are never printed or logged.
- The bot must be a group admin with these rights: delete messages, pin messages, restrict members.
- Works in many groups at once. Templates, settings, raids and leaderboards are per group. Registration is per person, shared across groups.

## 1. Members

- `/addusers @a @b @c` (admin): adds the starting list of usernames.
- People are added automatically when they send a message or join, and removed when they leave.
- Each person is linked to their Telegram user ID once the bot sees them, so username changes don't break tags.
- People with no Telegram username can't be preloaded. They're added the first time they message.
- `/removeuser @name` (admin): takes someone off the tag list.
- `/members` (admin): shows who is and isn't registered.
- `/inactive` or `/inactive 14` (admin, sent privately): who hasn't commented on any raid in that many days (14 by default), for clearing out inactive members. It also lists Vercenaries below 30% in the last 2-week cycle, and gives a Remove button per person (see 9c). Grouped as registered (with when they last commented, or "never"), not registered (they can't be tracked), and ambassadors. Admins and the bot are left out. People the bot first saw within those days are listed apart as new, not counted yet. If there were no raids in that time, it says so. Names open the person's profile when tapped; nobody is notified. A long list is split over several messages. It's only ever sent privately: if the bot can't message the admin, the group just gets a note on how to get it (the names would notify everyone listed).

## 2. Registration

- `/register` in the group: the bot replies with a Register button that opens a private chat with the bot.
- In the private chat, the bot asks two questions in a row:
  1. X profile: accepts `@name`, `name`, or an `x.com` / `twitter.com` link. Saved in one format. The bot looks up the X account ID so tracking survives handle changes.
  2. Verona address: must be a valid `xion1...` address. The checksum is checked, so typos get rejected.
- At the end it shows both answers with a Confirm button.
- One X account and one Verona address can each belong to only one Telegram user.
- `/me` in the private chat shows what you registered. `/cancel` stops registration halfway.
- Running `/register` again updates the details.
- Wallet addresses are never posted in a group. They only appear in the admin CSV files.

## 3. `@all` (admins only)

- First it tags registered members in batches of 5.
- Then it tags unregistered members in batches of 5. Every one of those batches says: "UNREGISTERED USERS: register with /register to get tracked for raids."
- No cooldown: admins can use `@all` and `@raidall` as often as they like.
- `/all` works the same. Editing an old message that says @all does not tag again.
- Tag messages delete themselves after 4 hours. Delete times are saved, so this still happens after a restart.

## 4. Raids

- Named templates per group: `/settemplate` saves the default one, `/settemplate fun` saves one called fun.
  The admin types the command in the group, and the bot asks for the template in a private chat. The admin
  sends text there, or a photo with the template as its caption to attach that image. It must contain `{link}`.
  Bold, italics and links are kept.
- Template variables: `{link}`, `{xname}` (X display name of the post author), `{xhandle}`, `{xprofile}`.
  The author is looked up with the X API when a key is set, otherwise with X's public embed service.
- `/templates` lists them, `/template fun` previews one, `/deltemplate fun` deletes one. Lists and previews are sent privately.
- `@raidall` (admin, also `@allraid`, `/raidall`, `/allraid`), optionally followed by a template name:
  1. Uses the X link in the same message, or the latest X link the same admin posted.
  2. Tags everyone, the same way as `@all`.
  3. Posts the chosen template with the link and author filled in, with its image if it has one.
     If the group has no templates yet, it posts a built-in raid message instead: "RAID TIME", "Go comment:", then the link.
  4. Pins it with notification. It is never unpinned.
- Raiding your own message: write your own raid message with the X link and `@raidall` in it (for example "Big news, go comment! @raidall <link>"), or post it first and then reply to it with `@raidall`. Your message is pinned as it is and becomes the raid; no template is posted, and it isn't deleted. A single word right after `@raidall` with nothing else ("@raidall fun <link>") is taken as a template name; if there's no such template the admin gets a hint.
  The bot tags everyone, pins your message with a notification and tracks the raid. No template is needed
  and none is posted. Extra words after `@raidall` are fine. Only `@raidall <template name>` as a reply
  posts that template instead, using the link from the message you replied to.
- `@all` as a reply still only tags. It never starts a raid.
- A raid lasts 12 hours, or until `/endraid`.
- More than one raid can be live at the same time. If several are live, `/endraid` sends the admin buttons privately so they can pick which one to end.

## 4b. Keeping the chat clean

- Bot commands are deleted from the group about 3 seconds after they're sent.
- `@all` / `@raidall name <link>` sent on their own are deleted too. A real message around them is left alone.
- Answers that only matter to the admin go to that admin in a private chat, never the group. Only if Telegram says the bot can't message that admin (they never pressed Start, or they're anonymous) does a short answer go to the group instead; `/inactive`, the `/raffle` preview and raffle problems never do. This covers
  confirmations, errors, usage hints, lists (`/feeds`, `/templates`, `/members`), template and
  welcome previews, the `/settemplate` and `/setgreet` setup, the `/endraid` buttons, and problems posting or
  pinning a raid. Each private answer starts with the group's name.
- If the bot can't message the admin (they never pressed Start on it, or they post as an anonymous admin), the
  answer shows in the group instead, with a note on how to get it privately. It deletes after 15 seconds, or after
  1 minute for lists and previews. `/settemplate` and `/setgreet` need the private chat, so they only show that note.
- `/raidhelp` and `/leaderboard` are for everyone, so they stay in the group and delete after 1 minute.
- The /register button deletes as soon as someone opens the bot through it, or after 15 seconds.
- The lock notice is removed when the chat unlocks.
- A "Chat unlocked" summary is removed when the raid's final summary is posted, since the final one has the full results.
- Kept: the pinned raid message, the final raid summary, and the weekly leaderboard.

## 5. Tracking (X API)

- While a raid is live, the bot checks the post's replies every minute (`TRACK_INTERVAL_MINUTES`, also every minute while the chat is locked, `LOCK_CHECK_INTERVAL_MINUTES`).
- Each check fetches every reply under the raid post (`conversation_id:<post> is:reply`), from anyone, so
  nothing is missed. One search per raid per check.
- Every reply fetched is saved for the raid. Members are credited from all saved replies, so someone who
  registers mid-raid, or whose X account ID is only found later, still gets credit for an earlier comment
  without anything being fetched again. Spam and outsiders' replies are saved but never counted. Saved
  replies are cleared when the raid ends.
- Each check covers the time since the last one, up to 30 seconds ago (X only shows posts in search about
  30 seconds after they're made), plus 30 seconds of overlap with the previous check, so a reply X took
  longer than usual to show is still caught. Nothing falls between checks. Most replies are fetched once;
  the ones in the overlap can be fetched twice. The first check has no start, so it gets the whole thread.
  If a check fails, the window doesn't move and the next check fetches it.
- X returns at most 2,000 replies per fetch (newest first). If a window has more, the bot remembers the
  older part it didn't get yet and fetches it first, oldest last, up to 3 fetches per check (10 for the final
  check), so no comment is skipped on a very busy post.
- The final check when a raid ends searches up to 20 seconds ago (X allows 10 at the closest; the extra
  time covers clock differences), so comments made in the last moments of a raid still count.
- Replies are matched to members by X account ID only; the search doesn't ask X for author profiles, which may be billed as user reads. Members who registered before the X key was set get their ID looked up once.
- The post author's name for `{xname}` comes from X's free embed service first; the paid API is only used if that fails.
- Only registered members count.
- Any reply in the post's thread counts, but only one per person. The time of their first reply is used.
- Each person's response time is saved, for example "2m 14s after the raid started".

## 6. Lock

- `/raidlock 15 60m` (admin): locks the chat for non-admins until 15 registered members have commented on the latest live raid, or until 60 minutes pass, whichever comes first.
- `/raidunlock` (admin): ends the lock early.
- The lock notice updates itself while the chat is locked: how many registered members have commented so far
  ("3 of 10" with a progress bar) and the time left. It edits the same message, only when something changed,
  and costs no extra X reads.
- Only works while a raid is live.
- The group's permissions are saved before locking and restored exactly afterwards.

## 7. Summaries

- When a lock ends and the raid is still running, the bot posts a short "CHAT UNLOCKED / RAID STILL ONGOING"
  message: the raid link, how many registered members have commented so far, why it unlocked (target hit,
  lock time over, or an admin unlocked) and how long the raid still runs. No fastest or missed lists.
  The count and time left in it update live (edited in place, about once a minute, only when something
  changed) until the next update replaces it or the raid ends.
- While a raid runs, every 4 hours (`RAID_UPDATE_HOURS`, 0 turns it off) the bot posts "RAID STILL ONGOING"
  with the link, the time left and how many have commented so far. It tags nobody. It's a reply to the raid's
  message when the bot posted that message; on a raid started from someone's own message it's posted on its own,
  so that person isn't notified every time. Each update replaces the previous one and removes any earlier "Chat unlocked" message of the raid, so only one "still ongoing" message shows. Its count and time left update live until the next update replaces it. None is posted at the very end. If the bot was offline
  through several update times, it posts just one when it's back.
- When the raid ends, the final summary is posted: how many commented, the fastest commenters, and how many
  registered members missed it (just the number: nobody is named in public for missing a raid). The "Chat unlocked" messages and the latest update are deleted then, so only the final summary stays.
  They're deleted even if the final summary couldn't be posted, since the raid is over either way.
- Telegram doesn't let bots change text size, so headings use bold capitals and emoji to stand out.
- Names in summaries and leaderboards are written without @, so they don't ping people again.

## 8. CSV reports (admins only, sent privately)

- `/raidcsv` gets the latest raid, `/raidcsv 3` gets a specific raid, and `/raidcsv all` gets every raid (including raids from before a leaderboard reset).
- The bot deletes the command from the group and sends the file to the admin in a private chat. Each admin presses Start on the bot once.
- Layout: the raid number, raid link and start time are listed once at the top of the file. Below them is one row per member.
- Member columns: Telegram username, link to their X profile, Verona address, registered yes/no, raided yes/no, reply link, reply time, time after raid start.
- People with no Telegram username show their Telegram display name instead.
- `/raidcsv all` repeats this block for each raid, with an empty row between raids.
- `/raidcsv summary` is the whole leaderboard since the last reset: one row per person in the group. At the top: the reset date (or "the first raid"), how many raids count, and the scoring. Columns: rank, Telegram username, X profile link, Verona address, registered, points, raids joined, fast bonus, streak bonus, current streak, best streak, average reply time. People with points come first, ranked; everyone else in the group follows with zeros (registered first), so it's clear who hasn't joined. People who scored but have since left the group are kept.

## 9. Leaderboard

- The leaderboard counts every raid started since an admin last reset it (all raids if it was never reset).
- Scoring:
  - 1 point per raid joined
  - +1 bonus for commenting within 10 minutes
  - +1 for every 2 raids joined in a row. A missed raid starts the count again, so 5 in a row, a miss, then 2 more gives 2 + 1 streak points.
  - a raid that is still running only counts once joined; not having joined it yet doesn't break a streak
- The streak shown is the run someone is on right now. Ties are broken by streak, then by average reply time.
- `/leaderboard` shows the top 10, how many raids count, and the scoring.
- Every Monday (UTC) the leaderboard is posted in the group, and admins privately get the `/raidcsv summary` file with Verona addresses, for rewards.
- `/resetleaderboard 4` (admin): counts the leaderboard and the raffle round from raid #4 onwards (for leaving out test raids). Raids numbered below N never count, even if they finish later. It refuses a raid that already counted in a raffle (it finished before the last draw). Same confirmation; the admin gets the current standings first; nothing is deleted.
- `/resetleaderboard` (admin): asks the admin privately to confirm with buttons. On "Yes, reset", the admin gets the final standings as a CSV, then the leaderboard starts from zero. Nothing is deleted; past raids stay in `/raidcsv all`. A raid running at the time of the reset counts on the new leaderboard once it finishes (raids count in the round they finish in).

## 9b. Raffle

- **Rounds.** A round runs from one raffle (or leaderboard reset) to the next. Only finished raids count: a raid counts in the round it finishes in, so one still running at a draw counts in the next round. Raffles are on Mondays at 2 PM UTC: a round is ready once it began before this week's Monday (at most one raffle a week) and at least 7 raids have finished in it.
- Every Monday from 1:30 PM UTC (30 minutes before the draw), if the round is ready, the bot reminds the group's admins privately, once. If it isn't ready, nothing is sent and it waits for next Monday. The draw itself is always started by an admin. `/leaderboard` shows the round's progress ("5 of 7 raids done").
- **Who's in.** Registered members of the group who joined at least 70% of the round's finished raids, rounded down (4 of 7, 5 of 8, 7 of 10). Someone who registered, or joined the group, during the round only needs that share of the raids since then, plus any earlier raid they still commented on. Ambassadors are left out. Every leaderboard point (from finished raids) is one ticket. Winners of the last raffle can win again. `RAFFLE_ENTRY_PERCENT` on the server changes the 70%.
- **Internal win limit (admins only).** Anyone who won 2 or more prizes in the group's last raffle can win at most 1 prize in the next one (or the draw's max, if that's lower). They enter with all their tickets; once they win 1, the rest of their tickets come off the wheel, like reaching the max. It lasts one raffle. Members are never told: `/rafflerules`, `/mystats`, the entry list and the results don't mention it. Only the admin's private preview ("Max 1 win this time", with how many they won last time) and the winners CSV ("limited" column) show it. Each limited person's cap is saved with the raffle, so a draw finished after a restart comes out the same.
- **`/rafflerules`** (everyone): the raffle rules: earning tickets, rounds, who can enter, prizes and the fair draw. In a group the rules stay until someone runs `/rafflerules` again; then the older copy is deleted, so there's only ever one copy in the chat (remembered across restarts). Ambassadors are left out. Every leaderboard point is one ticket. Winners of the last raffle can win again.
- **`/raffle 60`** (admin): $60 in $5 tickets, max 3 wins ($15) per person. `/raffle 50 5 2` sets the amount, ticket price and max wins. At most 30 prizes per draw. It works while raids are running (they count next round), but not before the round is ready or if nobody qualifies.
- The admin first sees privately who's in, with tickets, and how many prizes can actually be won (if everyone left has hit the max, the rest isn't won). Nothing is posted until they press "Start the draw".
- **The draw**, live in the group:
  1. The bot posts who's in, with their tickets (the whole list, over several messages if needed, so anyone can check the draw), and the drand round it will use: a public random number (drand quicknet, a new one every 3 seconds) about 30 seconds away. If Telegram is so slow posting the list that the number may already be out, the draw is called off and nothing changes.
  2. When that number comes out, every winner is decided from it. The raffle is saved and the leaderboard resets (a new round starts), before the show, so the result stands even if the bot restarts. If anything goes wrong during the show, the results and files are still posted. If the bot restarts mid-draw, it posts the results (with a note that the live draw was cut short) when it's back, worked out again from the saved drand number; it checks this at startup and every hour, and never posts them twice.
  3. Live spins, one message per prize. Every ticket is its own thin slice with its owner's name, scattered around the wheel in its owner's colour. It blurs a little while spinning fast and slows down to stop on the winner. The bar under the wheel shows whose ticket is passing the arrow, then the winner and their tickets ("11 tickets out of 98"). Each win takes that ticket off the wheel; someone who reaches the max wins has all their tickets taken off. If fewer prizes can be won than the amount allows, the wheel counts only those ("Prize 1 of 6"). Each spin is a short video clip; once it has played it's swapped for a still of the result, so it doesn't replay forever. The next spin is made while one is on screen.
  4. The replay: the spin clips are joined (no re-drawing, so it's quick) into one video with an opening card and a winners card, for anyone who missed it. Once it's posted, the separate spin messages are deleted, so the chat keeps the entry list, the replay and the results. If video can't be made on the server, the spins are GIFs, there's no replay, and they stay.
  5. The winners card (an image) with the results as its caption: each winner (tagged, so they get a notification), their wins, amount and starting tickets, the total, anything not won, and the drand round.
  6. The admin who started it privately gets the winners CSV (Telegram username, X profile, Verona address, wins, amount, tickets, limited) and the round's final leaderboard CSV.
- If drand can't be reached, the draw is called off and nothing changes. The bot never falls back to its own random numbers.
- **Checking a draw.** Tickets are numbered from 0 in the order of the posted list (most tickets first; each person's tickets together). For prize k, take drand's randomness R for that round (hex), compute sha256 of the text "R:k", read it as a number, and take it modulo the tickets left: that's the winning ticket among those left. Remove it (and all of a person's tickets once they reach their max, which is 1 for anyone under the internal win limit) before the next prize. Every raffle is stored with its drand round, randomness, entries and winners.
- **`/ambassador @name`** (admin): leaves someone out of raffles. They still earn points and show on the leaderboard. `/ambassador remove @name` undoes it, `/ambassador` on its own lists them. Replying `/ambassador` to someone's message works too. The summary CSV has an "ambassador" column. It also works before someone has joined: they're marked by username and it applies when they join. Ambassadors are never gated.

## 9c. Vercenary onboarding and purges

- **The join gate** (`/gate on`, per group, admin): someone new who joins is muted and the group sees "Welcome to the Verona Inner Syndicate @name ⚔️ Tap below to register and take the oath. You'll be able to chat once you're done." with a **⚔️ Take the oath** button that opens a private chat with the bot. Admins, ambassadors (they get the usual `/setgreet` welcome), exempt members and Vercenaries aren't gated. `/gate on` marks everyone registered at that moment as exempt. `/gate off` lets anyone still waiting chat. `/gate` shows the status.
- **Timeouts:** after 24 hours without the oath, one reminder in the group, tagging them. After 48 hours they're removed (banned and unbanned at once, so the invite link still works).
- **The private chat:** (1) registration, one question at a time (X username, then Verona address), with an intro saying there's no wallet connecting and nothing to sign; skipped if they're already registered. (2) The rules. (3) The Vercenary Oath, with an **⚔️ I swear** button. (4) "You're officially Vercenary #N" and the raffle info. Then they're unmuted, their welcome is deleted, and the group sees "@name has taken the oath. Welcome, Vercenary #N ⚔️". The bot keeps their Telegram ID, X username, Verona address, number and the time they swore.
- Members who were already in the group, aren't exempt and register later are sent through the oath too (the bot asks Telegram whether they're in the group, so this works for people it never saw post). Someone can take the oath before joining; they aren't muted when they join.
- **Numbers** count up from #6 and are kept if someone leaves and rejoins. A purge retires the number. After #100, retired numbers are reused, lowest first. A purged person who comes back takes the oath again and gets a new number.
- **`/exempt @name`** (admin): someone who doesn't need the oath. Works before they join. `/exempt remove @name`, `/exempt` lists them.
- **Purge cycles** are 2 weeks long and end on purge Fridays at 1:30 PM UTC (every other Friday, the first on 18 Dec 2026); the purge itself is at 2 PM UTC. Participation is the share of the cycle's finished raids someone commented on (only raids since they could take part count). Someone is judged at the end of a cycle only if they were a member for all of it, so everyone gets 2 full weeks. Zones: 70%+ safe and in the raffle, 50 to 70% safe, 30 to 50% caution, below 30% purge.
- **The purge list** goes to every admin of a gated group privately at 1:30 PM UTC on purge Fridays, and `/inactive` (or `/inactive 30`) sends it on demand: everyone with no raid comments in that many days, plus Vercenaries below 30% in the last finished cycle. It comes with a **🧹 Start purge** button and a **Remove** button per person (no button removes everyone).
- **The purge, in public:** Start purge locks the chat and posts "🧹 THE PURGE HAS BEGUN 🧹 / Purge #N · The chat is locked until it's over...". Remove only works during a purge: each one removes that person (they can rejoin with the link, and a Vercenary's number is retired) and posts "🧹 @name has been purged: <reason>", where the reason is "low participation (2 of 9 raids, 22%)" for a Vercenary below 30%, "never registered", or "no raids in the last 2 weeks". Pressing Remove for someone already gone posts nothing. People known only by username (never seen, so no Telegram ID) get a **Purged by hand** button: the admin removes them in Telegram, and the button posts their purge message and counts them. A purged member who was exempt loses the exemption, so they take the oath if they come back. Someone who takes the oath during a purge is given the group's permissions from before the purge, so they can chat once it ends. **✅ Finish purge** (or `/endpurge` in the group) posts "✅ THE PURGE IS COMPLETE" with how many were purged and the next purge date, and unlocks the chat. Nothing is deleted. A purge left 30 minutes without a Remove finishes by itself. A purge can't start during a `/raidlock`, and `/raidlock` can't start during a purge.
- **`/mystats`** (everyone, always answered privately; typed in a group the command is tidied away): Vercenary number, this cycle's participation ("9 of 12 raids, 75%") and zone, whether they're in this round's raffle and with how many tickets, leaderboard rank, points and streak, and when the next purge check is.

## 10. X feed

- `/feedon VeronaOfficial` (admin): posts that account's new X posts into the group. `all` at the end also includes replies and reposts.
- `pin` at the end also pins each new post with a notification to everyone, like a raid post. Without `pin`, nothing is pinned. `all` and `pin` can be used together in any order, for example `/feedon VeronaOfficial all pin`.
- Running `/feedon` again for the same account replaces its settings, so `/feedon VeronaOfficial` on its own turns pinning off.
- **Feed raids.** With `pin`, every new post (and quote post) from that account is also a raid by itself: the pinned feed post is the raid message, it's tracked for 12 hours like any raid (live updates, final summary, leaderboard points, raffle tickets), and nobody is tagged. The post gets a line "🚨 RAID: like, repost and comment. Your comment earns raid points". Replies and reposts are posted and pinned but aren't raids: a reply sits in someone else's thread (every comment in that whole thread would count), and a repost is someone else's post. If a raid already tracks a post (for example `@raidall` on a post the feed already made a raid), no second raid is started; the admin is told the comments count under the existing raid. Each feed raid costs X API reads like any raid.
- Feed pins are never unpinned by the bot.
- `/feedoff VeronaOfficial` stops it, `/feeds` lists what's on. Any number of accounts and groups.
- Starts from the newest post, checks every minute (`FEED_INTERVAL_MINUTES`), sends images when a post has one, and caps at 10 posts per check so a long outage doesn't flood the chat. A check that finds no new posts costs nothing.
- One X request per account per check, even when several groups follow the same account.
- Needs the X API key.

## 10b. Backups

- The bot's owner is set with `BOT_OWNER_ID`. Only the owner gets backups or can run `/backup`, because a backup
  holds every group's data.
- Once a day (`BACKUP_INTERVAL_HOURS`), the bot sends the whole database file to the owner in a private chat,
  with a short summary: number of groups, registered people, raids, templates and feeds.
- `/backup` sends one right away. In a private chat it answers there. In a group the command is removed and the
  file still goes to the owner privately; nothing is posted in the group.
- Someone who isn't the owner gets "Only the bot's owner can use /backup." If no owner is set, `/backup` replies
  with the sender's Telegram ID so the owner can set it.
- The copy is made with SQLite's backup feature, so it's consistent while the bot runs. Restoring means putting
  the file at `DB_PATH` (and removing old `-wal`/`-shm` files) before starting the bot.
- If the owner can't be reached (they never pressed Start), the bot tries again an hour later.

## 11. Command names

- Chosen so they don't clash with Rose: `/raidlock`, `/raidunlock`, `/greet`, `/setgreet`, `/raidhelp`.

## 12. Welcome message

- `/setgreet` (admin): set the same way as the template, in a private chat with the bot. It includes a Register button.
- Posted automatically when someone joins.
- `/greet` (admin) posts it on demand. When used as a reply to someone, it's linked to that person.
- It deletes itself once the person registers, or after 24 hours, whichever comes first. Telegram doesn't let bots delete messages older than 48 hours.
