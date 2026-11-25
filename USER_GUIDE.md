# Resume AI: user guide

Everything is set up. The web app is deployed, the database is migrated, and the desktop app is installed on your PC with its `.env` filled in. This guide is about *using* it.

## Starting the app

Double-click **`E:\Projects\Resume_generator_New\resume_ai_desktop\run.bat`** (or pin it to the taskbar). The first start after a reboot takes a few seconds longer while the embedded browser warms up.

Sign in with your web app account (the same e-mail and password you use at beastresumebuilder.vercel.app). The app remembers the session; you only type the password again after **Log out**.

## First-time setup (once, about 5 minutes)

1. **Settings** (gear icon next to your name, bottom of the sidebar) → **Test connection**. Expected: "Web app reachable · Signed in · AI job check available".
2. **Job Search** → click **JobRight** or **HiringCafe** → sign in to that site in the embedded browser, exactly as you would in Chrome. The login is kept.
3. **Resume Generating** → **Import Prompt** → pick your prompt file (.txt or .md). This is the text that is sent to ChatGPT with each job description. Optionally **Import Resume** (.pdf, .docx or .txt) if your prompt expects your current resume to be attached.
4. The first time you **Start** a run, the embedded browser opens chatgpt.com. Sign in there too (e-mail and password works best; Google sign-in often refuses embedded browsers). The login is kept.

Your prompt and resume stay on this PC. They are only ever sent to ChatGPT inside the message, never to the web app.

## Daily workflow

### 1. Collect jobs (Job Search tab)

Browse JobRight or HiringCafe in the embedded browser. **Every job you click is saved automatically**; a toast at the bottom confirms it:

| Toast | Meaning |
| --- | --- |
| Saved: Company · Role | Added to the queue. |
| Already saved | You opened it before. |
| Skipped: LinkedIn job | LinkedIn pages are never saved (they need their own login). |
| Skipped: no job description | The page had no readable description. |
| Not saved: page needs sign-in | Sign in on that page, then open the job again. |

You can keep browsing and clicking; nothing else is needed. A job's tab closes by itself once it is saved or skipped (a page that needs you, such as a sign-in, stays open), and the list you opened it from comes back to the front.

**Auto / Manual** (switch at the top right of the page; the app remembers your choice):

- **Auto** (default) works as described above: JobRight and HiringCafe, every job you open is saved.
- **Manual**: the JobRight / HiringCafe buttons are hidden and the address bar becomes editable, so you can open any job site (type an address, or words to search the web). Nothing is saved while you browse. When you've reviewed a job, press **Save job** in the blue bar above the browser. The app reads the page the same way as Auto (link, company, role, job description) and adds it to Saved Jobs. If something is missing (for example a site that shows only an application form), or the AI check thinks it isn't a job posting, a **Review before saving** window opens with what was found; fill in or fix the company, role and description, then **Save job**. Once saved, the job's tab closes (a job you opened in the same tab goes back to the page before instead). The button shows **Saved** when the job is already in Saved Jobs, and **Generated** when you already have a resume for it. LinkedIn jobs can't be saved, and a page that needs sign-in or a "verify you are human" check must be finished first.

**Mark applied on JobRight** (checkbox at the top right, on by default, both modes): once a JobRight job is saved (or was already in Saved Jobs / Generated Resumes), the app opens that job's **...** menu on JobRight and chooses **Already Applied**, the same as doing it yourself. JobRight then stops showing the job, so the list only shows jobs you haven't saved yet. When the job was opened from a JobRight list, it is done on that list (the job's card disappears); otherwise on the job's own page. It only changes the job's status on JobRight: nothing is applied for. Skipped jobs (LinkedIn source, for example) are left alone. If JobRight's menu can't be found, a short note says so and the job stays saved. Untick the box to stop it.

### 2. Check the queue (Saved Jobs tab)

The list of everything waiting to be generated, oldest first.

**Add job** (top right) adds a job you found anywhere: **Job URL** (optional), **Company**, **Role** and **Job description**, then **Confirm** (greyed out until company, role and a description of at least 100 characters are filled) or **Cancel**. The job joins the end of the queue, marked **Added by hand**. With a link, it is checked like Job Search ("Already in Saved Jobs" / "Already in Generated Resumes"), and the generator opens the page but keeps what you typed. Without a link, the app asks first when the same company and role is already saved or generated, and the generator works from what you typed without opening any page (Human Check still shows it in the review panel). A job without a link is never put on the shared job list.

Search, sort, tick rows and **Remove selected** for the ones you don't want. A **Needs attention** badge means the page could not be read automatically (sign-in wall, consent page, "verify you are human", error); open it in Job Search, fix it, and it will be retried on the next run.

**Company and role names are tidied** wherever a job is read (Job Search, the generator, Saved Jobs on the web, the extension): legal endings such as Inc, LLC, Ltd and Corporation are dropped from the company, and Remote / Hybrid / a location / a job or requisition number are dropped from the role ("Senior Data Engineer - Remote (US) | R-12345" becomes "Senior Data Engineer"). When a page hides the company, it is taken from the job link (boards.greenhouse.io/**acme**/…, jobs.lever.co/**acme**/…, **acme**.wd5.myworkdayjobs.com, careers.**acme**.com…).

**Saved Jobs on the web** (web app → My Jobs → Saved Jobs) shows this list as last synced, with the same tools, plus **Bulk add** (paste many job links at once). Jobs added there reach this app at its next sync; jobs removed there leave the queue here at the next sync. Skip reasons show there once this build has synced.

**Check duplicates** (top right) cleans the list before you generate. It removes a saved job when

- the same company and role is already in the list (the oldest copy is kept, the later ones go), or
- a resume was already generated for that company and role.

"Same" ignores capitals, punctuation, "Inc"/"LLC" and notes such as "(Remote)", and reads "Sr." as "Senior"; "Senior Engineer" and "Engineer" at one company stay two jobs. A job with no company or role is never removed. When it finishes, a small message says how many went, for example **3 duplicate jobs removed (2 already saved, 1 already generated)**, or **No duplicates found**. The button is greyed out while a generation run is working. It takes well under a second even with 20,000 saved jobs.

**One profile on several PCs.** Sign in with the same profile on each PC; they keep each other up to date through your account's database (directly, not through the web app):

- A resume generated on one PC appears on the others (Generated Resumes, Dashboard) at their next sync, and its job leaves their Saved Jobs queue, so it is never generated twice.
- A job removed from Saved Jobs on one PC is removed on the others too.
- Each PC syncs at start-up, at the start and at the end of each generation run, when you close the app, every 12 hours (Settings → Automatic sync: off, 1, 6, 12 or 24 hours), and when you press **Sync now** (click the sync status at the bottom left). It no longer syncs every few minutes, when you open a page, or after every change: changes wait (the chip says how many) and go up together. When nothing changed on either side, a sync is one tiny request.
- Two PCs can run a generation at the same time: before each job a PC claims it for 30 minutes, so the other PC skips it ("another PC is generating this job") and a job already done elsewhere leaves the queue.

**Shared job list (several profiles).** Every job a profile saves is also put on a shared list in the database. Only **administrators** and profiles an administrator **approved** (web app → Admin → Users → Shared jobs → Approve) pick up everyone's jobs; every other profile receives only its own finds (from its other PCs), and jobs it received from others before approval was required leave its Saved Jobs at its next sync (they come back if it is approved). Approved profiles pick the jobs up into their own Saved Jobs at each sync. A small message says how many arrived, and those rows carry a blue **Shared** chip. Each profile keeps its own progress:

- A job you already made a resume for in this profile (same link, or same company and role) is not added.
- **Remove** and **Check duplicates** only affect the profile you are in; a job you removed does not come back.
- When one profile makes a resume for a job, the job disappears only from that profile's list.
- Shared jobs keep the time they were first found, so every profile still generates oldest first.
- A profile reading the shared list for the first time gets the jobs found in the last 14 days.

### 3. Generate resumes (Resume Generating tab)

The browser is on screen before you start (it opens ChatGPT, so you can check you are signed in), and its address bar is open: type any address. Press **Ctrl+F** in either browser (Job Search or Resume Generating) to find words on the page, as in Chrome: **Enter** / **Shift+Enter** for the next / previous match, **Esc** to close.

Press **Start** and choose a mode:

- **Human Check** (use this for your first few jobs): for each job the app opens the page, reads company, role and job description, and shows them in the review panel. Check them, correct the company or role if needed, and press **Next**. The app then pastes the prompt + job description into ChatGPT, waits for the JSON reply, validates it, and saves the resume. **Cancel Job** skips it (it stays in Saved Jobs, marked **Skipped**).
- **Automation**: the same, but each step continues by itself after a countdown (5 seconds by default, adjustable in Settings). Jobs that need a person are set aside after 20 seconds and marked **Needs attention**; the queue continues. You can leave the PC and come back.

**Generate only some jobs:** tick jobs in the **Job Queue** (click a row or its checkbox; **All** / **Clear** at the top), then press **Start** and choose **Human Check**. "Generate only the N selected jobs" is on, and the run works on just those, oldest first, even if they were skipped before or need attention. The queue shows only those jobs while the run is on. Untick that option to run the whole queue as before. Automation always runs the whole queue.

While an Automation run is on, the **Start** button becomes **Stop** (it stops at the next safe point; the current job finishes or is left in the queue, never half-saved). **Run log** shows what happened step by step.

In **Human Check** the button becomes **Stop step**, with **Stop run** next to it:

- **Stop step** stops only the automatic part of the step that is running; the job stays open. While the app is reading the job, open the right page yourself (the real job site, say) and press **Continue**: the app reads the page in front and shows the review panel. While ChatGPT is answering, finish it yourself in ChatGPT (send, regenerate, edit) and press **Continue**: the app reads ChatGPT's latest reply, validates it and saves the resume. **Skip job** instead leaves it marked Skipped.
- After a step you finished yourself, a card shows **Resume saved: role at company**: **View resume** opens it in Generated Resumes, **Next job** carries on.
- **Stop run** ends the whole run, as Stop does in Automation.

**Skipped jobs stay in Saved Jobs**, marked **Skipped** with the reason (LinkedIn job, ChatGPT did not answer, cancelled by you…). Runs leave them out; tick **Retry skipped jobs** in the Start dialog to try them again, or remove them in Saved Jobs (the **Skipped** filter lists them).

**ChatGPT needs you** (it asks you to sign in, or shows a Cloudflare "verify you are human" check, as a full page or as a box over the chat), in both modes: the run waits for you, with no time limit. The ChatGPT tab comes to the front, the taskbar button flashes, and an alert says what to do. Complete it in the ChatGPT tab yourself (the app never clicks the check). As soon as the message box is back for 3 seconds, the run carries on by itself and sends the message again; **Continue now** does that at once, **Stop run** ends the run. The job is not skipped and nothing restarts while it waits.

**ChatGPT did not open or did not answer** (the page and its message box not ready within **5 minutes**, no reply started within **2 minutes**, its "Something went wrong" notice, or the reply not finished after the 9-minute limit): the app closes that ChatGPT tab, opens a fresh chat and sends the whole prompt again, up to **3 tries** per job (the Run log shows "reopening ChatGPT (attempt 2 of 3)"). After the last try the job is set aside as "ChatGPT did not answer". Each of these limits can be changed in **Settings → ChatGPT timing**.

**Pasting the prompt**: a long prompt goes into ChatGPT in slices of up to 8,000 characters (a paste of 10,000 or more would become an attachment). Each slice is checked before the next one; the pause after each slice is 20 ms by default (Settings → ChatGPT timing → Pause after each prompt slice). Raise it only if the Run log shows pastes being retried.

When ChatGPT itself is down (it did not answer **three jobs in a row**, or it says your **usage limit** is reached):

- **Automation** does not wait on an alert. It closes the run (all its tabs close) and starts it again **5 minutes** later, with the same choices you made in the Start dialog. It keeps doing this every 5 minutes until resumes are generated again. The jobs ChatGPT failed on go back in the queue (they are not marked Skipped). A card in the top-right corner counts down: **Restart now** starts at once, **Don't restart** calls it off. Pressing **Stop** yourself never triggers a restart, and nothing restarts when no jobs are left.
- **Human Check** pauses and asks, as before: fix it in the browser, then **Retry**, or **Stop run**.

A run keeps going when Resume AI is minimized, covered by other windows, or on another Windows desktop (Ctrl+Win+Left/Right): the app keeps ChatGPT writing its reply even when it is not on screen. Every tab has its **X**; the tabs the current job is working in refuse to close until that job is done. Don't use the embedded ChatGPT tab yourself during a run, except after **Stop step**.

One resume takes roughly 1–3 minutes, most of it waiting for ChatGPT.

### 4. Use the results (Generated Resumes tab)

Every generated resume, newest first. Per row:

- **PDF** / **DOCX**: saves the formatted resume into your Downloads folder (set in Settings). The file is made on this PC, so it works offline and without the web app. It uses the web app's template (the same look as the web app and the extension); the app reads the template from your account's database about every 15 minutes and keeps the last copy for offline use.
- **Copy** buttons: the ChatGPT conversation link, the job page link, or the resume JSON.
- **Status** dropdown: Generated → **Applied** → **Shortlisted** / **Rejected**. Set it when you apply and when you hear back; the Dashboard counts these.
- **Show details**: PDF preview, the job description that was used, and the JSON.

The app never applies to a job for you. Open the job link, apply as usual, then set the status to Applied.

### 5. Watch your numbers (Dashboard tab)

Generated / Applied / Shortlisted counts for today, this week or this month (your local time), an activity chart and a status breakdown. Click a card or a legend entry to jump to the matching resumes.

## Applying from the web app (Generated Resumes page)

Open https://beastresumebuilder.vercel.app/generated in Chrome with the MKResumeBuilder extension installed and signed in.

- The page lists only resumes you have **not applied with yet**. Once a resume is marked Applied (or Shortlisted / Rejected) it moves to the **Applications** page, with a small "Desktop" badge.
- **ChatGPT URL**: Copy. **JD URL**: click the address to copy it ("URL copied").
- **Apply** (right end of a row): opens the job's application page (the real form when the desktop app found it, otherwise the JD page) in a new tab, with the extension's side panel showing that resume: **Download PDF / DOCX**, **Save Resume**, the ChatGPT link and **Mark as applied**. Fill in the form, then press **Mark as applied**; the row moves to Applications. If the page itself says the application was submitted, the panel offers to mark it for you.
- **Apply jobs** (next to Import DB): starts with the oldest generated resume, the same way. After you mark it applied, the panel asks "Shall we go ahead with the next job?". **Yes** opens the next one in a new tab; **No** stops. Nothing opens without a Yes.
- If the side panel does not appear by itself, click the extension's toolbar icon on that tab: the tab already knows which resume it belongs to. If you click through to the form in a new tab, the panel follows.
- The panel also checks your application history for this job (the same link, its apply link, or the same company and role). When you already applied to it, it shows a red **You already applied to this job** with the date, and a **Remove & next job** button: it deletes this generated resume (the desktop app drops its copy at the next sync), closes the tab and opens the next generated resume. A similar but not identical role shows a yellow warning instead.
- "Not this job: open the generator" in the panel returns that tab to the normal generator.

## The web app

The resumes appear on **https://beastresumebuilder.vercel.app/generated** after the next sync (at the end of each generation run, every 12 hours, when you close the app, or at once with **Sync now**). Status changes made on the web come back to the desktop at the next sync. The sidebar chip at the bottom shows the sync state; click it for **Sync now** and details.

The Applications page on the web shows the extension's applications plus every desktop resume you have applied with; the ones still waiting are on Generated Resumes.

## Settings (gear icon)

| Setting | What it does |
| --- | --- |
| Web app URL | Leave as is unless you move the site. |
| Name on resumes | Your name as the web app renders it. |
| Automatic sync | Off, or every 1, 6, 12 (default) or 24 hours. Start-up, each generation run, closing the app and **Sync now** sync anyway. |
| Automation delay | Countdown before each automatic step, 1–30 seconds. |
| Downloads folder | Where PDF/DOCX go. |
| ChatGPT timing → Open wait | How long a ChatGPT tab may take to load and show its message box: 1–30 minutes, **5 by default**. |
| ChatGPT timing → Reply must start within | After the prompt is sent: 30–900 seconds, 120 by default. |
| ChatGPT timing → Whole reply limit | 2–30 minutes, 9 by default. |
| ChatGPT timing → Tries per job | Fresh chats tried before a job is set aside: 1–10, 3 by default. |
| ChatGPT timing → Pause after each prompt slice | 0–1,000 ms, 20 by default (it used to be about 50 ms plus a slow check). **Defaults** puts all five back. A sign-in or human check always waits for you, whatever these say. |
| Default dashboard period | Day / Week / Month. |
| Test connection | Checks the web app, your sign-in and the AI job check. |
| Open data folder | Your local database, browser profile and rendered documents. |

## Tips

- **Ctrl+B** collapses the sidebar.
- No internet? The app opens anyway and works on local data; it syncs when the connection is back. If a PC can never sync, use **Export DB copy…** (sync chip) and **Import DB** on the web Generated Resumes page.
- Only one window at a time: a second start says "Resume AI is already running".
- Your data: `%APPDATA%\ResumeAI\<account id>\` (database, browser logins, rendered documents). Logs: `%APPDATA%\ResumeAI\logs\resume_ai.log` (no resume or job text is ever logged).
- Admin tab (your account has the admin role): the user list and **View Profile** to see a user's dashboard, saved jobs and resumes as of their last sync, read-only.

## When something looks wrong

| Symptom | What to do |
| --- | --- |
| Wrong company or role in Human Check | Correct it in the review panel before pressing Next. If it happens on every job from one site, tell me which site and what it read; the page adapter needs adjusting. |
| "Needs attention" on many jobs | Open one in Job Search: usually the site logged you out. Sign in again. |
| ChatGPT reply rejected ("invalid resume JSON") | The prompt must make ChatGPT answer with the resume JSON only. Check the Run log and the prompt. (The resume is checked on this PC; the web app is not needed for it.) |
| PDF/DOCX shows an error | The record's resume JSON is damaged or not in the resume format: open **Show details** → JSON to check it. Files are made on this PC; the web app is not needed. |
| Sync chip shows an error | Click it for the reason. "Rejected" rows list resumes the database refused and why. "The database does not have the desktop sync functions yet" means the latest Supabase migration has not been run. |
| Run waits with "ChatGPT needs you" | ChatGPT wants a sign-in or a "verify you are human" check. Do it in the ChatGPT tab; the run continues by itself. |
| App won't start | Run `SETUP_DESKTOP.bat` once; it repairs the environment. |

This build has not been exercised against the live JobRight, HiringCafe and ChatGPT pages yet, only against local copies of them. Run the first two or three jobs in Human Check mode and compare what the app read with the page. If anything is off, tell me what you saw and I'll adjust it.
