# Contributing

There are four ways to help: submit a job, report a bad row, ask for a company, or improve the scraper.

## 1. Submit a job

Open a [new issue](../../issues/new/choose) with the **Add Job Listing** form. Within a minute a bot comments with a check of your submission and labels it `valid` or `needs-fix`. Edit the issue to fix anything it flags, and the same comment updates. The check is advisory: a maintainer reads the posting and decides. Once the maintainer adds the `approved` label, a workflow adds the row, and your issue closes after the row is on the board. If the row cannot be added, the bot comments the reason and removes the label.

Fill in the form and add nothing around it. A submission whose body holds HTML anywhere, such as `<!--` or `<details>`, or repeats a heading is not added, since either can show the maintainer other text than the row stores.

The scraper applies the rules below to every posting, and the bot runs the same rules on your title and location. A row has to meet all three.

### A cybersecurity, cloud engineering or solutions architecture role

The title names security work: security, cyber, infosec, threat, forensics, vulnerability, penetration testing, red team, SOC, CSIRT, DFIR, GRC or "governance, risk and compliance", identity and access, identity management or IAM, DevSecOps, or AI security and safety terms such as AI safety, AI red team, AI alignment, adversarial ML or safeguards. AI governance alone is policy over a company's AI use and stays out ("AI Governance & Automation Intern").

SOC, DoD and GRC terms count too: MDR, CSOC, SNOC, CSSP, SecOps, EDR, XDR, SOAR engineer or analyst, ISSO, ISSE, RMF or risk management framework, eMASS, STIG, ACAS, PKI, IT or technology risk, audit, auditor or controls, PCI DSS or PCI compliance, third-party or vendor risk with a cyber, IT, technology or security qualifier, identity governance, CIAM, IT/IA, attack sensing, and assessment and authorization or an A&A engineer, analyst or specialist. "Sec engineer" reads as security engineer. Critical infrastructure protection counts beside an engineer, developer, scientist or researcher role or on an internship. "Junior RMF Analyst", "MDR Analyst I", "IT Auditor I" and "Software Engineer II - CIAM" are in. ISSM is a manager and stays out with "Information Systems Security Manager", and an SEC analyst files with the regulator. A plain "Third Party Risk Analyst I" is credit work, "IT Audit Associate - Financial Audit" is finance audit, medical device reporting (MDR), the FAA's ACAS X and a clinical account specialist (ACAS) are other senses, and all stay out. So are the military senses of threat: all-source threat intelligence, counter threat finance, threats to aerospace operations and a mission support threat engineer in modeling and simulation, unless the title has another cyber term. A SoC beside a CPU, a GPU or the word "embedded", or before a chip discipline such as design, software, firmware, validation or architecture ("SoC Software Engineer", "Memory Subsystem Intern - SoC Architecture"), is a system on a chip and stays out.

Security engineering that names its product counts when the title is a software engineer, software developer or secure software intern, or opens with research intern or research scientist: cross domain solutions, crypto agility, root of trust, secure software and secure AI. "Software Engineer for Crypto & Cross Domain Solutions Intern" and "Research Intern - Self-Improving & Secure AI Agents" are in. "Finance Intern - Secure AI" and "Software Engineer 1 - Secure Communications" (radio work) are out.

A security product counts when it leads an engineer, administrator, analyst, developer, architect or consultant role, at most one word apart: Splunk, CrowdStrike, SailPoint, Okta, Zscaler, Qualys, Tenable, Rapid7, Fortinet, FortiGate, Microsoft or Azure Sentinel, Palo Alto Networks or Palo Alto firewall, PAN-OS, Netskope, Saviynt, Ping Identity, ForgeRock, and firewall. "Junior Splunk Engineer" and "Firewall Engineer I" are in. A product named elsewhere in the title ("Associate Pricing Analyst, Okta", "Software Engineer I - Splunk") does not count, and neither do Splunk observability roles.

An engineering title also counts when it names a security team: identity, authentication, privacy, anti-abuse, fraud protection, compromise, network firewall or anti-tamper, as in "Software Engineer II - Compromise & Fraud Protection". Privacy beside ads names ad measurement, not a security team, so "Frontend Software Engineer Intern - Ads Measurement Signal and Privacy" is out. Network, systems administration and SRE titles need a security word like any other title. A plain "Network Engineer I" is out.

Cloud engineering counts at any employer, with or without a security word, because the skills overlap: a title where cloud, AWS, Azure or GCP leads an engineer, engineering, developer, administrator, architect or technician role, as in "Cloud Engineer II", "Azure Administrator I" or "Cloud Engineering Intern"; "cloud support" or "cloud operations" before associate, engineer, analyst, technician or specialist, as in "Cloud Support Associate"; "cloud consultant"; or a DevOps, platform, infrastructure, site reliability or systems engineer, or SRE, title that names the cloud after the role ("DevOps Engineer I - AWS"). A non-technical job on a cloud team ("Junior Scrum Master, Cloud Engineering", "Associate Cloud Business Analyst") is out, as are cloud cost and FinOps, data center operations, cloud hardware design, point clouds and Saint Cloud, MN. A product engineer on a cloud team ("Software Engineer II - Windows in Cloud") and CRM, ERP and SaaS suites named Cloud ("Salesforce Service Cloud Developer", "Oracle Cloud HCM Developer", SAP, Workday, ServiceNow, Tableau, Genesys) are out. Oracle Cloud Infrastructure counts.

Solutions architecture counts at any employer when the title has an internship, new-grad or early-career word from the lists below (a level I or II is not enough): solutions architect, solutions or solution engineer and solutions consultant, as in "Associate Solutions Architect, Early Career - 2027" or "Associate Solution Engineer". A solutions title that names a non-technical function, such as partner, business or project ("Associate Partner Solutions Engineer"), is out except at a security company, as on a cloud team, and so is one that names data engineering or a hardware or materials discipline, mechanical engineering (MechE) or network planning: "Data Solution Engineer Intern", "Associate Solutions Engineer Intern - Data Warehouse", "Materials Solutions Engineer Intern" and "Signal Integrity Solutions Architect Intern". A sales or presales engineer also needs a technology word such as cloud, software, SaaS, security, IT, network, data, AI or platform, since "Field Sales Engineer I - HVAC" is industrial sales. A flat or leveled "Solutions Architect" is an experienced hire and stays out, and so do a plain "Customer Engineer" and "Customer Solutions Engineer", which field-service companies use for repair technicians.

A bare "security" before specialist, technician, associate, assistant, coordinator, investigator or operator needs a second term, such as cyber, information, IT or network: "IT Security Specialist I" is in, "Security Specialist II" and "Investigator 2, Security" are out. A security officer is a guard unless the title says information security, cyber or an ISSO form ("Information System Security Officer", "IS Security Officer 1"), so "IT Security Officer I" and "Network Security Officer I" are out. A bare SOC is not that second term, since a guard force runs its own operations center: "Security Associate - SOC" is out. SOC 1 and SOC 2 are audit reports, so "SOC 1 Analyst" is out and "SOC 2 Compliance Analyst" counts as GRC; "SOC Services" beside audit "Assurance" is report work too. A forensics title that names a lab, chemistry, toxicology, DNA or biology is a crime or pharma lab, and healthcare forensics or a forensics coder is medical billing review ("Healthcare Forensics Coder"). Both are out unless the title also says digital, computer, cyber, mobile, network or malware.

Each row gets one of these categories, and the form offers **Not sure** if none fits: AI Security & Safety, Offensive Security, SOC & Detection, Threat Intelligence, Forensics & IR, AppSec & ProdSec, Cloud & Infra Security, Identity & IAM, GRC & Risk, Security Engineering, Cloud Engineering, Solutions Architecture, and Engineering @ Security Co.

At a company whose main business is security (🛡️ in [companies.md](companies.md)), a title does not need a security word. Any title with one of these words counts: engineer, developer, software, DevOps, SRE, researcher, scientist, analyst, infrastructure, platform, backend, frontend, full stack, machine learning, detection, architect, or a presales or services consultant (solutions, domain, services or technical consultant). A sales engineer counts there too, and so does a title that opens with research intern or summer research intern, or says member of technical staff.

The charter covers engineering at these companies, so an analyst or researcher title with no other technical word is out when it names a business function: business, legal, pricing, operations, market or competitive intelligence, sales, revenue, finance, UX or user research, IT support, help desk, or a bare "IT Analyst". "Associate Pricing Analyst" and "Jr IT Analyst" are out. "Research Analyst I", "Data Analyst I" and "Fraud Analyst" stay, and a security word always wins, so "IT Security Analyst I" is in.

### An internship, new-grad or early-career role

The title has to say so:

- **Internship:** intern, internship, co-op, summer analyst, student trainee, or a season with a cohort year such as "Summer 2027". An "Associate - Summer 2027" title is a Big 4 full-time start and counts as new grad, while a "Summer Associate" stays an internship.
- **New grad:** new grad, university or college grad, graduate, rotational, early talent, a development, analyst or pathways program (but not a "Development Program Specialist" who runs one), early in profession, or a cohort year such as "2027".
- **Early career:** junior or jr, associate, entry level, early career or early careers, apprentice or apprenticeship, trainee, residency or fellowship (one with a past year has no level), tier or level 1 and 2, level 0 (also "Level I" or "Level II"), L1 or L2, or a level I or II after the job noun ("SOC Analyst II", "Security Analyst - I", "Security Analyst (I)"). Assessor, examiner, auditor, handler, ISSO and ISSE count as job nouns, and Lockheed's "Engr Asc" reads as associate.

A title posted at several levels that reach III or 3, such as "Cyber Analyst II / III", "SOC Analyst Tier 1-3" or "Cybersecurity Analyst (Level 2 or 3)", may be hired at the senior level, and so may one that spells its span in words, a low level (associate, junior or entry level) joined to a higher one (mid, mid-level, mid-career or experienced) in either order, such as "Cybersecurity Engineer (Associate or Mid-Level)", or "Software Engineer (Associate/Experienced)" at a security company. It gets in only when the posting's description is available and its easiest route passes the years rule below, as in "Level 2: Bachelor's + 2 years ... Level 3: Bachelor's + 5 years".

Four kinds of title with no level word can still get in when the scraper reads the posting:

- **Any role whose posting says so,** at any employer: "0-2 years", "0 to 2 years", "no prior experience", an "entry level role" or "entry level position" (hyphenated or not) or an "entry level opportunity" makes it early career, and a description that addresses new graduates makes it new grad. A mention in passing ("from recent graduates to industry veterans") does not level a title. It has to address the reader, as in "open to recent graduates" or "a new grad role", or ask for a degree earned recently.
- **An AI security or safety role** needs the posting to show an early-career level: a ceiling such as "0 to 2 years" or "no experience required", or a stated floor of 2 years or less.
- **A security role** needs the posting to state its experience with every stated count at 2 years or less, as in "2+ years of web protocols, common security attacks, and remediation" under "Security Engineer, AWS Security". One count above 2 keeps it out, including one route of a degree ladder ("Bachelor's Degree with 5 years ... Doctoral Degree with 2 years"); years offered in place of a degree are not counted. The title has to name security work in its own words: a security term from the first section, a security product or a security team beside an engineering role. A bare "security" counts only before analyst, engineer, developer, tester, responder, researcher, scientist, architect or hunter, so "Security Administrator" and "Security Operations Center Agent" stay out. The title also needs a practitioner's role noun somewhere, such as analyst, engineer, developer, researcher, consultant, administrator, operator, specialist, officer or auditor, so "Cyber Insurance Broker" stays out. A title that names a higher rank stays out too (journeyman, established, experienced, intermediate, advanced, expert, professional, mid, mid-level or mid-career, a level III or above, "multiple levels"), and so does a job beside the security work: sales or presales, policy, liaison, program, instructor, writer, targeting or all-source.
- **Any other role at a security company** needs a ceiling such as "0 to 2 years", "less than 2 years" or "no experience required". A stated floor of 2 years or less is not enough on its own.

The submission check reads only the title and location, not the posting, so it flags a title with no level word; the maintainer then reads the posting and decides.

**Years of experience.** A full-time role gets in when the posting's required floor is 2 years or less. The floor is what the posting requires, not the most it mentions:

- Preferred or nice-to-have qualifications do not count, including a count the posting marks "preferred" or "ideally".
- Counts about the employer ("our 50+ years of experience") or an age bar ("at least 21 years old") do not count.
- A range counts from its low end, so "2 to 4 years" passes.
- When a posting offers routes by degree ("BS and 5 years, or MS and 3, or PhD and 0"), the easiest route counts.
- A stated ceiling of 0 to 2 years, or "no experience required", wins over any other bullet.
- Internships are exempt.

So an "Analyst II" posting that asks for 2 years is in, and a "Security Engineer I" posting that requires 4 is out.

**Titles that are always out:**

- **Seniority:** senior, sr, snr, staff, principal, lead, manager, director, VP, AVP, head of, chief, distinguished, fellow, executive, expert, SME, supervisor, leader, managing consultant (Mastercard's "Associate Managing Consultant" too), associate partner or associate consult partner (but not an associate partner engineer or architect, the entry rung of channel presales), level III or IV (3 or 4), and L3 or L4. Architect titles are out unless the title also has an internship, new-grad or early-career word from the lists above; a bare level I or II after the job noun is not enough. "Member of Technical Staff", "Associate Staff", a "Campus Graduate ... Full-Time Senior Associate" and "Office of the Chief Information Security Officer" name a level or a team, not a senior role.
- **Physical and facility security:** security guard, physical security, video security, industrial or personnel security, executive protection, transportation security, protective services, security forces, security badging, electronic security (cameras and badge readers), a corporate GSOC or "global security operations" center unless the title names cyber or information security, workplace violence and protective intelligence, and "Security Officer" unless it names information security, cyber or an ISSO form.
- **Security that is not information security:** social, food, energy, border, homeland, national, campus, event, regional, global, corporate, facility or fire and security, security cooperation, a security resiliency center, workplace security that is staff safety (a digital, modern or IT workplace is the staff's own IT, so its security counts), and a tradable security (security settlements, security and derivatives, security master, pricing, valuation or lending), unless the title also names cyber work ("Cybersecurity Intern, Homeland Security" is in). A corporate security engineer secures the company's own IT and counts.
- **Business functions:** sales (a sales engineer is not a sales role), account executive or manager, marketing, recruiters and talent acquisition, customer success, business development, equity research, underwriters, cyber insurance claims roles such as "Cyber Claim Specialist", underwriting for insurance or credit unless the title names an engineer, developer, architect, administrator, SRE or DevOps role, a security analyst, or IT, information, network, application, cloud, product or data security ("Machine Learning Engineer II (Underwriting ML)" works for an underwriting team; a bare cyber names the line of cover), accounting, internal audit unless the title names IT or technology audit or cyber work, model risk, SOX, attorneys, counsel and paralegals, administrative and executive assistants, and facilities roles. Finance, treasury, revenue, billing, human resources, payroll, procurement, supply chain, customer support, recruiting and workplace are out unless the title also names security work, as in "Security Engineer I, Payments & Billing" or "Security Engineer I, Workplace Technology".
- **Hardware and manufacturing:** ASIC, SoC design or verification, chip design, any other SoC (system on chip) title with no security word, since a SOC is an operations center and an SoC is a chip, and mechanical, electrical, chemical, industrial, civil, manufacturing or process engineering, at a security company too, and a mechanical, electrical, chemical, industrial, civil or manufacturing engineer with a design, test, hardware, development or optimization specialty ("Mechanical Design Engineer I", "Electrical Test Engineer I"). Silicon is out unless the title names security work, as in "Silicon Security Researcher".
- **Placeholder postings:** talent communities, talent networks, general interest, and hackathons.
- **Roles most students cannot apply to:** return offers for current interns (intern conversion, return or returning intern, "For 2026 Interns Only", former intern), DoD SkillBridge slots for active-duty members, programs reserved for service members, veterans and military spouses (a military fellowship or development program, a veterans transition or integration program), returnships for professionals back from a career break, hiring events, and an internship whose season has already passed.
- **Retail and plant security:** asset protection, security licence postings, and hourly shift work with a pay rate in the title.

### In the United States

The role is in the US or remote within the US. The form accepts:

- `City, ST`, for example `Arlington, VA`
- a full state name, for example `Arlington, Virginia`. A town that shares a foreign city's name needs its state code: `Hamburg, NY` and `Vienna, VA`, not `Hamburg, New York` or `Vienna, Virginia`.
- `Arlington VA` and `Washington, D.C.`
- `Remote (US)` or `Remote`, and `United States`. A remote scope that names another region or leaves out the US, such as `Remote (Europe)`, `Remote (Worldwide)` or `Remote (Non-US)`, is out.

Separate several locations with `;` or put one per line. The bot shows the form it will store, such as `Arlington, VA`. A foreign location next to a US one is dropped, and a role with no US location is out, as is one whose title places it abroad ("Support Engineer I - UK", "... located at Ramstein AFB, Germany"). A bare `Remote` beside only places abroad reads as remote from there, so `London, UK; Remote` is out; write `Remote (US)` for a US remote option.

The application link must go to the posting itself, not a careers homepage, and open without a login. Paste it as one `http://` or `https://` URL with no spaces or backslashes.

## 2. Report a bad row

Use the **Report a Listing** form when a row is closed, is not a security role, is too senior, is outside the US, sits in the wrong table, or duplicates another row. Quote what the posting says, such as the years it asks for. Deleting a row by hand only sticks once its posting is gone, because the scraper re-adds any live posting it finds. A maintainer takes a scraped row down with an entry in `overrides.yml`, which holds the posting's `url`, `verdict: reject` and a one-line `reason`. The next scrape removes the row and keeps the posting off the board. When several rows share one cause, a report leads to a rule change as well.

## 3. Add a company to the scraper

The easy way is the **Request a Company** form: give the careers URL and a role you saw there, and a maintainer adds and verifies the board.

To do it yourself: if an employer uses Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Pinpoint, Workday, Oracle Recruiting Cloud, Eightfold, Phenom, or iCIMS Jibe, add it to [`companies.yml`](companies.yml) in a pull request and the scraper picks up its roles.

Find the identifier from the company's careers page URL:

| Platform | Careers URL looks like | companies.yml entry |
| -------- | ---------------------- | ------------------- |
| Greenhouse | `boards.greenhouse.io/acme` or `job-boards.greenhouse.io/acme` | `- name: Acme` / `slug: acme` |
| Lever | `jobs.lever.co/acme` | `- name: Acme` / `slug: acme` |
| Ashby | `jobs.ashbyhq.com/acme` | `- name: Acme` / `slug: acme` |
| SmartRecruiters | `jobs.smartrecruiters.com/Acme` | `- name: Acme` / `slug: Acme` |
| Workable | `apply.workable.com/acme` | `- name: Acme` / `slug: acme` |
| Recruitee | `acme.recruitee.com` | `- name: Acme` / `slug: acme` |
| Pinpoint | `acme.pinpointhq.com` | `- name: Acme` / `slug: acme` |
| Workday | `acme.wd5.myworkdayjobs.com/External` | `- name: Acme` / `tenant: acme` / `instance: wd5` / `board: External` |
| Oracle | `acme.fa.us2.oraclecloud.com/...CandidateExperience/en/sites/CX_1` | `- name: Acme` / `host: acme.fa.us2.oraclecloud.com` / `site: CX_1` |
| Eightfold | `acme.eightfold.ai/careers?domain=acme.com` | `- name: Acme` / `tenant: acme` / `domain: acme.com` |
| Phenom | `careers.acme.com/us/en/search-results`, page source loads `cdn.phenompeople.com` | `- name: Acme` / `host: careers.acme.com` / `lang: en_us` / `country: us`, read off the `/us/en/` path |
| Jibe | `careers.acme.com/jobs/12345`, and `careers.acme.com/api/jobs?keywords=cyber` returns JSON with `totalCount` | `- name: Acme` / `host: careers.acme.com` |

Set `security_company: true` for companies whose main business is security, such as vendors and consultancies. It lets the technical titles listed under section 1 through without a security word.

Add the board only if the employer's own website links to it. Greenhouse, Lever, Ashby, Recruitee and Pinpoint hand back the apply link, and the scraper keeps it only on the vendor's domain or a host listed under the company's `apply_hosts` (for example `careers.airbnb.com`). Any other link falls back to the vendor's page for that job.

Before opening the PR, prove that the scraper reads the board and that the board is the employer's, and paste both lines into the PR template with the page on the employer's site that links to the board:

```bash
python .github/scripts/scrape_jobs.py --dry-run --board ashby  # "Checking Acme (ashby/acme)... ok (N postings", N above zero
python .github/scripts/check_slugs.py --board ashby            # the entry's owner line names the employer
```

Workday, Oracle, Eightfold, Phenom and Jibe report no owner name, so the page on the employer's own site that links to the board is the proof.

## 4. Improve the scraper

The filtering logic lives in [`classify.py`](.github/scripts/classify.py): the keyword taxonomy (cyber keywords, new-grad/early-career signals, seniority rejects) and the US location rules. It is dependency-free and fully covered by `test_classification.py`, so add a case there for any change. The ATS scrapers, persistence, and orchestration live in [`scrape_jobs.py`](.github/scripts/scrape_jobs.py). PRs that tighten precision or add coverage are welcome. Include a few example titles the change affects, and update section 1 of this file when a rule a submitter reads changes.

`test_corpus.py` judges the titles of a full scrape and every stored row, and fails when a rule change moves any of their verdicts. If the moves are intended, rerun it with `--update` to rewrite `fixtures/title_corpus.tsv`, read every changed line, and name the moved titles in the PR. `test_corpus.py --base origin/main` lists the same moves without touching the file.

## Testing locally

```bash
pip install --require-hashes -r requirements-dev.txt
ruff check .github/scripts                            # lint
python .github/scripts/test_classification.py         # classification spot checks (run after keyword changes)
python .github/scripts/test_corpus.py                 # title-verdict snapshot of a full scrape; --update after an intended move
python .github/scripts/test_scrapers.py               # offline ATS-parser tests
python .github/scripts/test_reader.py                 # the posting reader and its gate on the board
python .github/scripts/test_community.py              # issue forms, submission checks, approval flow
python .github/scripts/test_health.py                 # output checks and the scraper health alarm
python .github/scripts/test_site.py                   # the Pages board and its feeds
python .github/scripts/test_notify.py                 # release notes and alert-issue comments
python .github/scripts/test_wiring.py                 # CI runs every suite, pinned actions, form categories
python .github/scripts/check_outputs.py               # validate listings.json and the README tables
python .github/scripts/reader.py < posting.json       # one live reader verdict; calls Claude, needs ANTHROPIC_API_KEY
python .github/scripts/scrape_jobs.py --dry-run       # full scrape + classify, writes NOTHING
python .github/scripts/scrape_jobs.py --dry-run --board greenhouse --limit 3  # fast single-board iteration
python .github/scripts/check_slugs.py                 # find configured slugs that return no jobs (exits 1 if any)
python .github/scripts/compare_runs.py before.log after.log  # what a change flips between two dry-run logs
```

> ⚠️ `python .github/scripts/scrape_jobs.py` **without** `--dry-run` hits every live API and overwrites `listings.json`, `README.md`, `companies.md`, and `.github/data/`. Use `--dry-run` for local testing.

## Working with an AI coding agent

[AGENTS.md](AGENTS.md) is the agent-facing map of the repo: who writes which files, how to
verify a change, and the rules for classifier edits. Codex, Cursor and Copilot read it
directly, Gemini CLI once its `context.fileName` setting names it, and `CLAUDE.md` imports it
for Claude Code. The skills under
[`.agents/skills/`](.agents/skills/) walk an agent through adding a company, repairing a board
that stopped returning postings and reviewing a change; they work as checklists for humans
too. A fourth, find-jobs, is for students: it searches the open roles with `find_jobs.py`.
`.claude/skills` and `.github/skills` are links to the same folder, so Claude Code and
Copilot's agent find them too. On Windows, clone with `git clone -c core.symlinks=true` for
the links to work.
