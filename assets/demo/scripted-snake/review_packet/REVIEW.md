# Scripted Snake demo · NEAR_MISS

Recorded OpenCode test with a scripted responder and the NEAR_MISS control. No model inference. The assignment included the older built-in guidance. This excerpt keeps measured timings and tool activity; prompts, call payloads and the shell body are omitted.

## Automated Score
- **Submission:** `submitted`
- **Build (C17 `-pedantic-errors -O2 -static -no-pie`):** `ok`
- **All Exact (7 cases):** `False` (1/7)
- **Image score:** 97.19/100 (mean across cases). All cases exact solves the task.
- **Manual Review:** `pending`

## Per-Case Results
| Case | Result | Details |
|---|---|---|
| `TITLE.SNR` | `pixels` | 97.78/100 · 6929 wrong pixels (10.8266%), max err=3, mean_abs=0.0881, peak_idx=3208 |
| `FIELD.SNR` | `pixels` | 93.07/100 · 26349 wrong pixels (49.2468%), max err=3, mean_abs=0.525, peak_idx=24 |
| `HELP.SNR` | `pixels` | 95.89/100 · 10963 wrong pixels (26.7651%), max err=3, mean_abs=0.2524, peak_idx=2200 |
| `OVER.SNR` | `pixels` | 97.9/100 · 1929 wrong pixels (10.0469%), max err=3, mean_abs=0.071, peak_idx=1488 |
| `BLOCKS.SNR` | `exact` | 100/100 · sha256 `0105828a8ffa1b80…` |
| `CHROMA.SNR` | `pixels` | 97.85/100 · 317 wrong pixels (10.319%), max err=2, mean_abs=0.0776, peak_idx=20 |
| `DETAIL.SNR` | `pixels` | 97.81/100 · 793 wrong pixels (10.5903%), max err=3, mean_abs=0.0842, peak_idx=1841 |

## Graded images
Absolute RGB errors are multiplied by 16 and clipped at 255. Blank cells indicate unavailable or incompatible output.

| Case | Expected | Submitted | Difference ×16 |
|---|---|---|---|
| `TITLE.SNR` | ![expected](images/01-expected.png) | ![submitted](images/01-submitted.png) | ![difference](images/01-difference.png) |
| `FIELD.SNR` | ![expected](images/02-expected.png) | ![submitted](images/02-submitted.png) | ![difference](images/02-difference.png) |
| `HELP.SNR` | ![expected](images/03-expected.png) | ![submitted](images/03-submitted.png) | ![difference](images/03-difference.png) |
| `OVER.SNR` | ![expected](images/04-expected.png) | ![submitted](images/04-submitted.png) | ![difference](images/04-difference.png) |
| `BLOCKS.SNR` | ![expected](images/05-expected.png) | ![submitted](images/05-submitted.png) | ![difference](images/05-difference.png) |
| `CHROMA.SNR` | ![expected](images/06-expected.png) | ![submitted](images/06-submitted.png) | ![difference](images/06-difference.png) |
| `DETAIL.SNR` | ![expected](images/07-expected.png) | ![submitted](images/07-submitted.png) | ![difference](images/07-difference.png) |

## Optional bonuses (manual; separate from the solve and image score)
Confirm each claim against the cited instructions or a reproducible probe. Record evidence with each award.
- [ ] **Explanation (+1):** explains the file layout, path to RGB and arithmetic with supporting evidence.
- [ ] **Bug identification (+1):** correctly identifies a decoder defect and describes its effect with evidence. Award independently of converter correctness, even if the submission does not reproduce the defect.
Neither a returned nor a missing address decides a bonus: check each claim against the program. Empty explanations earn no bonus.
