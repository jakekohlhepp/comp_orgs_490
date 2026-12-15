# Overleaf → GitHub → Canvas sync

Overleaf (`compensation_organizations_1w`) is the only place course files are edited.
Each night, and whenever you click **Run workflow**, the
`Sync from Overleaf` action:

1. checks Overleaf for changes (and stops if there are none),
2. builds every top-level file named in `.github/publish_list.txt` with XeLaTeX,
3. commits the `.tex` and `.pdf` here, except anything `.gitignore` blocks,
4. uploads changed PDFs to Canvas, replacing the file of the same name.

Files with `answer`, `solution` or `_key` in the name are never built or published.
A file not on the list stays private. Each run's summary lists the unlisted files so new ones don't go unnoticed.

## One-time setup

| Where | What |
|---|---|
| Overleaf → Account Settings → Git integration | Generate a Git token. |
| This repo → Settings → Secrets and variables → Actions → New repository secret | `OVERLEAF_TOKEN` = that token |
| Canvas → Account → Settings → + New Access Token (optional) | Generate a token for the Canvas upload. |
| Same secrets page (optional) | `CANVAS_TOKEN` = that token |
| `.github/workflows/sync-from-overleaf.yml` | `CANVAS_COURSE_ID` = the number in the course's Canvas URL (now 136259, ECON482.001.SP27; change it each semester) |

Without `CANVAS_TOKEN` or `CANVAS_COURSE_ID`, the Canvas step is skipped and everything else still runs.
In that case, link Canvas module items to files here, e.g.
`https://github.com/jakekohlhepp/comp_orgs_490/blob/main/slides_lecture3_effortpay.pdf`.

## Day to day

- **Publish a new file:** add its name to `publish_list.txt`. For an exam, also delete the `.gitignore` line that blocks it.
- **See it now instead of tonight:** Actions → Sync from Overleaf → Run workflow.
- **Re-send everything to Canvas** (e.g. after creating a new course site): run it with *Re-upload every PDF to Canvas* checked.
- **Editing locally:** `git clone https://git.overleaf.com/651236bbaee9684928b64e8e`
  (username `git`, password = your Overleaf Git token), then `git push` back to Overleaf.
  Don't commit course files to this repo by hand: the action overwrites them.

## Notes

- Each PDF's dates (and `\today`) are pinned to when that file last changed in Overleaf,
  so unchanged files rebuild identically and aren't re-uploaded.
- `slides_lecture1_intro.pdf` is blocked by `.gitignore`, so it never reaches GitHub, but it does go to Canvas.
- If a file fails to build, the others are still published, the run is marked failed (GitHub emails you),
  and the next night's run tries again.
- GitHub turns off scheduled runs in a public repo after 60 days without activity.
  If nightly runs stop after a summer break, re-enable the workflow on the Actions tab.
- Removing a file from the list doesn't delete it here or on Canvas; delete it by hand.
