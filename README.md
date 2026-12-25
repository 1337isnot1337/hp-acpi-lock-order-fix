# HP ACPI lock-order workaround

Build a machine-specific Linux ACPI override for the `GBAP` / `ECMX` deadlock found in some HP firmware.

**Experimental.** The original DSDT-only workaround booted on a Dragonfly G4, then the deadlock recurred through a second table. The paired DSDT and SSDT build has passed offline tests. It still needs a hardware boot and recurrence testing.

## The problem

The firmware's serialized battery method `GBAP` can acquire the embedded-controller mutex `ECMX`. The `_Q08` and `_Q09` controller event handlers acquire those locks in the opposite order. Two workers can end up waiting on each other indefinitely:

```text
battery worker:       owns GBAP → waits for ECMX
controller worker:    owns ECMX → waits for GBAP
```

Battery readers and other controller users then pile up in uninterruptible sleep. The machine can show a very high load average even when little CPU work is happening.

On the Dragonfly, both handlers also call `ODVP` after dropping `ECMX`. That method lives in the `DptfTabl` SSDT and takes `ECMX` again before calling `GBAP`. The December hang occurred on the `_Q09 → ODVP → GBAP` path.

Kernel bug 221842 and the October 23 Linux ACPI follow-up discuss the direct query paths.

- https://www.mail-archive.com/acpi-bugzilla%40lists.sourceforge.net/msg52308.html
- https://lore-kernel.gnuweeb.org/linux-acpi/6adbd0f1.963fedab.b2414.0d2b@mx.google.com/

## What this tool changes

It moves the relevant `GBAP` call before `Acquire (ECMX, 0xFFFF)` in `_Q08` and `_Q09`. It retains `GBAP`'s serialization. `_Q08` uses an otherwise unused local variable for the result.

If the DSDT references `ODVP`, the builder requires a matching SSDT. It moves the existing assignment to `Local0` ahead of the lock in `ODVP`. It checks that the SSDT body differs only by that two-instruction swap. Both the power calculation and the reads of the EC fields it uses stay inside the lock. The presence snapshot can be slightly older during a physical transition.

For each table the original methods must compile to the exact input bytes. The builder checks the full corrected disassembly against the intended edits and refuses unsupported layouts. A DSDT without an `ODVP` reference can still use the single-table workflow.

## Check other lock orders

Run the audit on private `iasl` disassemblies of the DSDT and the SSDTs from the same boot. Include dynamic tables if available. Use a directory containing just the tables you want to compare, with one version per table.

```bash
python3 audit_locks.py "$HOME/acpi-lock-order-dsl/"*.dsl
```

The JSON lists lock orders that participate in cycles, sample call chains, duplicate paths and unresolved names. It can flag a pair whose callers cannot run concurrently. It can also miss runtime behavior, indirect references and branch-dependent acquisitions. Keep the output private.

On HP 8B63, `GTMD` calls the serialized fan reader `GFVE` while holding `ECMX`. A separate WMI path can enter the reader first. A second candidate, battery reader `EC19`, has no known independent firmware caller. Neither was the cause of the captured battery deadlock.

For the reviewed HP 8B63 layout, `--harden-readers` is an **optional experiment** on the paired `inspect` and `build` commands. It removes the extra method lock from these two exact readers. Their existing controller locks, region checks and register accesses stay in place. The builder refuses changes in either input method. This option has passed emulator tests only. Keep the previous entry available and check fan readings and battery behavior after boot and resume.

## Requirements

- Linux, Python 3.10 or newer, and ACPICA's `iasl` compiler/disassembler.
- `CONFIG_ACPI_TABLE_UPGRADE=y` in the kernel used for the test boot.
- A boot configuration that permits ACPI table overrides. Kernel lockdown can prevent them; this project does not disable Secure Boot or lockdown.
- Access to the boot menu and a normal boot entry that does not load the override.

Install the distribution's ACPICA tools, for example:

```bash
# Debian / Ubuntu
sudo apt install acpica-tools

# Arch Linux
sudo pacman -S acpica
```

## Build locally

Start from a normal boot **without any ACPI override**. Capture both tables during that same boot. Keep the files private. Never publish a firmware dump or the `MSDM` table, which may include a Windows product key.

The example targets the paired Dragonfly layout. The SSDT number can change. Find the unique static SSDT with OEM ID `DptfTb` and table ID `DptfTabl` by reading the header. If the count differs from one, stop and inspect the firmware layout. Matching identifiers alone cannot establish that a table came from this machine.

```bash
git clone https://github.com/1337isnot1337/hp-acpi-lock-order-fix.git "$HOME/hp-acpi-lock-order-fix"
cd "$HOME/hp-acpi-lock-order-fix"
umask 077
mkdir -m 700 "$HOME/acpi-lock-order-input"
sudo cat /sys/firmware/acpi/tables/DSDT > "$HOME/acpi-lock-order-input/DSDT.aml"

capture_dptf() {
    sudo python3 -I - <<'PYTHON'
from pathlib import Path
import sys
tables = [p.read_bytes() for p in Path("/sys/firmware/acpi/tables").glob("SSDT*") if p.is_file()]
matches = [t for t in tables if t[10:24] == b"DptfTbDptfTabl"]
if len(matches) != 1:
    sys.exit(f"Expected one DptfTabl, found {len(matches)}")
sys.stdout.buffer.write(matches[0])
PYTHON
}
capture_dptf > "$HOME/acpi-lock-order-input/SSDT.aml"

python3 acpi_lock_order.py inspect \
  --input "$HOME/acpi-lock-order-input/DSDT.aml" \
  --ssdt "$HOME/acpi-lock-order-input/SSDT.aml"

python3 acpi_lock_order.py build \
  --input "$HOME/acpi-lock-order-input/DSDT.aml" \
  --ssdt "$HOME/acpi-lock-order-input/SSDT.aml" \
  --output "$HOME/acpi-lock-order-build"
```

For a supported DSDT with no `ODVP` dependency, skip the SSDT capture and omit `--ssdt` throughout. Only capture needs elevated access. The output directory must be new. The tool writes corrected AML, an uncompressed `acpi-lock-order.cpio`, a reviewable `changes.patch` and a `manifest.json` with table and archive hashes. It leaves the boot configuration alone.

## Test boot and rollback

Read https://github.com/1337isnot1337/hp-acpi-lock-order-fix/blob/main/docs/BOOT-TEST.md before booting. Keep a stock entry, and put the generated archive before the normal initramfs in a separate test entry. Load just one override archive.

After reboot, define `capture_dptf` again in the new shell and verify the live tables against the saved manifest.

```bash
cd "$HOME/hp-acpi-lock-order-fix"
umask 077
sudo cat /sys/firmware/acpi/tables/DSDT > "$HOME/acpi-lock-order-input/active-dsdt.aml"
capture_dptf > "$HOME/acpi-lock-order-input/active-ssdt.aml"
python3 acpi_lock_order.py verify \
  --input "$HOME/acpi-lock-order-input/active-dsdt.aml" \
  --ssdt "$HOME/acpi-lock-order-input/active-ssdt.aml" \
  --manifest "$HOME/acpi-lock-order-build/manifest.json"
```

Paired verification requires both hashes. An older single-table manifest verifies only the DSDT. Test battery reporting, power transitions, thermal behavior and suspend separately.

**Remove the override entry before any BIOS update.** A higher OEM revision in a local override can supersede a future vendor table. There is no firmware-version check at boot.

## Evidence

The hardware report covers an HP Dragonfly 13.5 G4, BIOS V90 01.13.01. The paired build remains experimental. The audit separates the November hardware results from the December recurrence and offline replay.

- https://github.com/1337isnot1337/hp-acpi-lock-order-fix/blob/main/docs/AUDIT.md
- https://github.com/1337isnot1337/hp-acpi-lock-order-fix/issues/1
- https://github.com/1337isnot1337/hp-acpi-lock-order-fix/blob/main/CONTRIBUTING.md

## Development

```bash
python3 -m unittest discover -s tests -v
```

Compiler tests require `iasl`; the interpreter test also requires `acpiexec`. They are included in the distribution packages above. Tests generate minimal ASL fixtures locally rather than bundling vendor firmware. The finite scheduling model is an abstraction of the relevant locks, not a machine-checked proof about the entire firmware or kernel.

Code is MIT licensed. Generated firmware tables retain their original ownership and are not distributed by this repository.

<details>
<summary>Citation and sources</summary>

If you use this workaround, please credit OpenAI Codex and Cinna Davis. Cite https://itsdavis.com/ and https://github.com/1337isnot1337/hp-acpi-lock-order-fix or the exact commit you tested. OpenAI Codex traced the lock cycle, implemented the patches and ran the offline checks.

Project page https://itsdavis.com/projects/all/hp-acpi-lock-order-fix/

For author context, link to https://github.com/1337isnot1337 and https://x.com/1337isnot1337.

</details>
