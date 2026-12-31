"""Generate the deterministic 20-document synthetic golden corpus for retrieval eval."""

from __future__ import annotations

from pathlib import Path

from docx import Document

CORPUS_DIR = Path(__file__).resolve().parent / "golden_corpus"

TEXT_DOCS: dict[str, str] = {
    "tax_filing_2025.txt": (
        "Annual Income Tax Filing Checklist (FY 2025-26).\n"
        "Collect Form 16 from employer payroll before July 15. Verify TDS deductions against Form 26AS "
        "and the Annual Information Statement (AIS). Keep medical insurance premium receipts for Section 80D "
        "deductions and tuition receipts for children. File electronically through the income tax portal and "
        "e-verify within 30 days using Aadhaar OTP to avoid late processing penalties.\n"
        "Long-term capital gains from equity mutual funds above the annual exemption threshold must be "
        "reported separately under Schedule CG. Save the signed ITR-V acknowledgement PDF in archives.\n"
    ),
    "resume_dhanush_2026.md": (
        "# Dhanush — Software Engineer\n"
        "## Summary\n"
        "Backend and desktop engineer focused on Python 3.14, local-first search systems, SQLite, "
        "vector databases, and React with TypeScript. Built offline document indexing tools using "
        "FastAPI, sentence-transformers, and Tauri v2.\n"
        "## Experience\n"
        "Software Engineering Intern (2025): Designed REST APIs with FastAPI and PostgreSQL, reduced "
        "p95 endpoint latency by 42 percent through composite indexing, and automated CI checks in GitHub Actions.\n"
        "## Projects\n"
        "Big-one: Privacy-first Windows file search engine combining Okapi BM25 with 384-dimensional dense "
        "embeddings fused via Reciprocal Rank Fusion.\n"
    ),
    "sql_notes.md": (
        "# SQLite Performance and Internals Notes\n"
        "Enable WAL mode (`PRAGMA journal_mode=WAL`) so concurrent readers do not block a single writer. "
        "Always configure `PRAGMA busy_timeout=5000` to survive transient write lock contention.\n"
        "Use `PRIMARY KEY (term, chunk_id) WITHOUT ROWID` for narrow clustered lookup tables to cut storage "
        "size and avoid an extra hidden rowid B-tree. Add a secondary index on `chunk_id` when deleting rows "
        "by document to prevent full table scans.\n"
        "Run `EXPLAIN QUERY PLAN` before adding indexes. Execute `VACUUM` offline after large deletions "
        "to reclaim unused database pages and compact free lists on disk.\n"
    ),
    "ml_study_guide.md": (
        "# Transformer and Embedding Study Guide\n"
        "Self-attention computes compatibility scores between query, key, and value projections so every "
        "token attends to relevant context across the sequence. Multi-head attention captures syntactic and "
        "semantic relationships in parallel subspaces.\n"
        "Sentence embedding models such as all-MiniLM-L6-v2 map short paragraphs into 384-dimensional unit "
        "vectors where semantic similarity is measured by cosine similarity rather than exact word overlap. "
        "Quantizing transformer weights from FP32 to INT8 reduces model memory footprint and speeds up CPU "
        "inference with minimal accuracy loss.\n"
    ),
    "laptop_warranty.txt": (
        "Lenovo ThinkPad E14 Gen 5 — Hardware Warranty Record.\n"
        "Serial Number: PF4X9K2M. Purchase Date: 2025-03-14. Extended Onsite Support valid until 2028-03-13.\n"
        "Battery health dropped below 78 percent capacity in November 2026; diagnostic ticket HW-7712 opened "
        "for free battery pack replacement under sealed battery coverage. Keep original invoice copy ready "
        "for the technician visit and back up local SSD files before handing over the motherboard.\n"
    ),
    "rental_lease_agreement.txt": (
        "Residential Rental Lease Agreement Summary.\n"
        "Premises: Apartment 4B, Greenview Residency. Monthly rent is 18,500 INR payable on or before the "
        "5th of every calendar month via bank transfer. Refundable security deposit equals 60,000 INR paid "
        "at move-in.\n"
        "Either party must provide a minimum 60-day written notice period before vacating. Minor electrical "
        "and plumbing repairs below 1,500 INR are handled by the tenant; structural repairs and painting "
        "remain the landlord's responsibility. Annual rent escalation is capped at 5 percent on renewal.\n"
    ),
    "health_insurance_policy.md": (
        "# Family Floater Health Insurance Policy\n"
        "Sum Insured: 10,00,000 INR with an annual deductible of 25,000 INR on top-up claims. Covers "
        "in-patient hospitalization, ICU charges, pre-hospitalization diagnostics up to 30 days, and "
        "post-hospitalization pharmacy bills up to 60 days.\n"
        "For cashless claims at network hospitals, submit the TPA pre-authorization form at least 48 hours "
        "prior to planned surgery or within 24 hours of emergency admission. Keep discharge summary, itemized "
        "hospital invoices, and doctor prescriptions for reimbursement claims.\n"
    ),
    "trip_itinerary_kerala.md": (
        "# Kerala Holiday Itinerary (5 Days)\n"
        "Day 1: Arrive at Kochi airport, explore Fort Kochi Chinese fishing nets and spice markets.\n"
        "Day 2: Drive to Munnar tea plantations, visit Eravikulam National Park and Mattupetty Dam.\n"
        "Day 3: Tea museum morning tour, transfer toward Thekkady wildlife sanctuary.\n"
        "Day 4: Overnight Alleppey backwater houseboat cruise with traditional Karimeen meal.\n"
        "Day 5: Return train from Alappuzha station under booking PNR-884120, departing 14:35.\n"
        "Pack light cotton clothes, rain jackets, mosquito repellent, and printed ID proofs.\n"
    ),
    "recipe_sambar_idli.txt": (
        "Traditional South Indian Idli and Tiffin Sambar Recipe.\n"
        "For soft idlis, soak parboiled rice and urad dal separately for 4 hours, grind to an airy batter, "
        "add salt, and let the batter ferment overnight for 8 to 10 hours until doubled in volume. Steam "
        "in greased moulds for 10 minutes.\n"
        "For sambar, boil toor dal with turmeric until mushy. Simmer drumsticks, shallots, and tomatoes in "
        "tamarind extract with sambar powder. Finish with a hot tempering of ghee, mustard seeds, fenugreek, "
        "dried red chilies, hing, and fresh curry leaves.\n"
    ),
    "git_cheatsheet.md": (
        "# Git Recovery and Workflow Cheat Sheet\n"
        "Save unfinished edits temporarily with `git stash push -u` and restore later using `git stash pop`.\n"
        "Use `git rebase -i HEAD~4` to squash noisy work-in-progress commits on a private feature branch. "
        "Bring a single bugfix commit onto another branch using `git cherry-pick <sha>`.\n"
        "When a commit seems lost after a bad reset or accidental branch deletion, inspect `git reflog` to "
        "find the previous HEAD commit and recover it cleanly. Use `git bisect` for binary search over "
        "commit history to locate the exact regression.\n"
    ),
    "rust_ownership_notes.md": (
        "# Rust Ownership, Concurrency, and Error Handling\n"
        "Every value in Rust has a single owner; passing a value moves ownership unless you borrow it via "
        "an immutable reference `&T` or exclusive mutable reference `&mut T`. Lifetimes ensure references "
        "never outlive the data they point to.\n"
        "Share read-write state across threads with `Arc<Mutex<T>>`. Never hold a `std::sync::Mutex` lock "
        "guard across an `.await` point or slow disk I/O call. Prefer explicit `Result<T, E>` and "
        "`Option<T>` handling with `?` rather than calling `unwrap()` in production code.\n"
    ),
    "budget_q4_2026.txt": (
        "Personal Monthly Budget Plan — Q4 2026.\n"
        "Groceries and produce: 9,500 INR. Electricity and cooking gas bills: 3,200 INR. Fiber broadband "
        "internet plan: 999 INR. Mobile recharge and cloud backup: 650 INR. Commute and fuel: 4,000 INR.\n"
        "Savings goal: Transfer 15,000 INR automatically on payday into the high-yield emergency fund "
        "account until the cash buffer reaches six months of core living expenses. Track discretionary "
        "dining out separately so weekend spending stays under 4,000 INR.\n"
    ),
    "car_service_log.txt": (
        "Hatchback Maintenance and Service History.\n"
        "2026-08-19 — Odometer: 42,800 km. Performed full synthetic 5W-30 engine oil change and replaced "
        "oil and cabin air filters. Front brake pads measured 2.5 mm and were replaced along with rotor "
        "cleaning. Completed four-wheel tire rotation, alignment, and balancing.\n"
        "Technician noted slight rubber wear on driver-side wiper blades and recommended checking coolant "
        "level and spare tire pressure before highway trips. Next scheduled service at 52,800 km.\n"
    ),
    "meeting_notes_alpha.md": (
        "# Project Alpha Launch Readiness Notes\n"
        "Attendees: Backend, Mobile, QA. Target release window: January 20.\n"
        "Launch blockers: public API rate limiting must enforce 120 requests per minute per API key, and "
        "retry backoff headers need integration tests. Uptime SLA target is 99.9 percent with automated "
        "pager alerts firing if error rates exceed 1 percent for 5 consecutive minutes.\n"
        "Action items: freeze schema migrations on Friday, verify canary rollback script, and publish "
        "updated API changelog docs for partner developers.\n"
    ),
    "incident_postmortem_outage.md": (
        "# Incident Postmortem — Checkout Latency & Error ERR-5032\n"
        "Impact: Between 18:10 and 18:42 UTC, checkout requests returned HTTP 503 with error code ERR-5032 "
        "for 14 percent of users.\n"
        "Root cause: A deployment introduced an unindexed SQL query inside a retry loop, exhausting the "
        "database connection pool within 6 minutes. Connections waited indefinitely with no statement timeout.\n"
        "Resolution: Executed immediate rollback of release v4.18, restarted exhausted workers, added a "
        "3-second SQL statement timeout, and verified the fix with load testing against a staging database.\n"
    ),
    "python_packaging_guide.md": (
        "# Modern Python Environments and Packaging\n"
        "Declare project metadata, Python version bounds, and dependencies inside `pyproject.toml`. Use "
        "`uv` or `python -m venv` to create isolated virtual environments per repository so global site-packages "
        "stay clean and builds remain reproducible.\n"
        "Prefer prebuilt binary wheels (`.whl`) over source distributions (`.tar.gz`) when installing native "
        "C or Rust extensions such as PyArrow, NumPy, or pythonnet. Lock exact dependency versions before "
        "deploying production services or building desktop bundles.\n"
    ),
    "gardening_balcony.txt": (
        "Balcony Kitchen Garden Care Guide.\n"
        "Cherry tomatoes and green chilies thrive in 12-inch terracotta pots with well-draining potting mix "
        "enriched with vermicompost. Place pots where they receive at least 5 hours of direct morning sunlight.\n"
        "Water thoroughly early in the morning when the top inch of soil feels dry; avoid soaking leaves at "
        "night to curb fungal mildew. For aphids and whiteflies, spray diluted cold-pressed neem oil mixed "
        "with a drop of mild liquid soap onto the undersides of leaves once a week at dusk.\n"
    ),
    "workout_plan_strength.md": (
        "# Four-Day Upper Lower Strength Program\n"
        "Day 1 (Lower A): Back squats 4x6, Romanian deadlifts 3x8, walking lunges, standing calf raises.\n"
        "Day 2 (Upper A): Bench press 4x6, weighted pull-ups 4x8, overhead press 3x8, face pulls.\n"
        "Apply progressive overload by adding 2.5 kg once all sets hit the target rep count with clean form. "
        "Aim for 1.6 to 2.0 grams of protein per kilogram of body weight daily and sleep at least 7.5 hours. "
        "Schedule a deload week every sixth week reducing working weights by 30 percent to aid recovery.\n"
    ),
    "research_notes_vector_db.md": (
        "# Vector Database Indexing and Compaction Notes\n"
        "Embedded LanceDB stores dense vectors alongside scalar columns in Apache Arrow `.lance` fragments. "
        "Incremental per-document inserts create many tiny fragments and accumulate historical `_versions/` "
        "manifest snapshots, increasing disk footprint and degrading brute-force scan latency.\n"
        "Calling `table.optimize(cleanup_older_than=...)` compacts fragments into fewer large files and "
        "prunes obsolete manifests. Above 50k to 100k chunks, build an ANN index (IVF-PQ or HNSW) to keep "
        "nearest-neighbor search sub-50 ms. When combining keyword and dense lists, Reciprocal Rank Fusion "
        "with smoothing constant k=60 avoids fragile raw score normalization.\n"
    ),
}


def build_corpus(target_dir: Path = CORPUS_DIR) -> list[Path]:
    target_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, content in TEXT_DOCS.items():
        p = target_dir / name
        p.write_text(content, encoding="utf-8")
        written.append(p)

    # Real DOCX document (exercises python-docx extraction end-to-end).
    docx_path = target_dir / "handbook_onboarding.docx"
    doc = Document()
    doc.add_heading("Employee Onboarding Handbook", level=1)
    doc.add_paragraph(
        "Welcome to the engineering team. Request your laptop and external monitor through the IT "
        "portal during week one. Install the WireGuard VPN client and enable hardware-key MFA before "
        "accessing staging environments or internal dashboards."
    )
    doc.add_heading("Paid Time Off and Expense Policy", level=2)
    doc.add_paragraph(
        "Full-time staff accrue 24 days of paid time off (PTO) per year plus public holidays. Submit "
        "vacation dates in the HR calendar at least two weeks in advance. Work travel, hotel stays, "
        "and conference registrations are reimbursed within 10 business days when itemized receipts "
        "are uploaded to the finance portal."
    )
    doc.save(str(docx_path))
    written.append(docx_path)
    return written


if __name__ == "__main__":
    paths = build_corpus()
    print(f"Generated {len(paths)} golden corpus documents in {CORPUS_DIR}")

