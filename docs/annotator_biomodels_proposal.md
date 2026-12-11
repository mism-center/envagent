# Proposal for the biomodel-annotator group: annotating BioModels entries so they can run

*From the envbuild side, 2026-12-03. Evidence: three platform-registered BioModels entries run through envbuild
(`rev5.3-live`, agent `gpt-6.2-sol`) on 2026-12-02, run id `explore-sbml-1`.*

## In short

- None of the three BioModels entries got a running environment. The agent's judgement was sound each time. What
  stopped it was the annotation: the first entry point named a tool that cannot run on the platform (MATLAB,
  COPASI), the alternatives were unordered and partly invented, and the curated simulation (SBML + SED-ML) had no
  runnable entry at all.
- The fixes are small and mostly about **ordering and honesty** of `execution.entry_points`, plus a short
  description of the model files. They need no new ontology work.
- This matters at scale. Curated BioModels entries are the most uniform model type the platform will see: about a
  thousand of them, each with an SBML master file and most with SED-ML. One rule in the annotator covers them.

## What happened

| entry (platform id) | annotation's first entry point | what the agent did | outcome |
|---|---|---|---|
| BIOMD0000000003, Goldbeter 1991 (`b74a71f8-6d38-4400-906e-80d4c1321260`) | `matlab BIOMD0000000003-matlab.m` | `matlab: not found`; switched to the annotated `octave BIOMD0000000003-octave.m` (the export "uses Octave lsode") | escalated; envbuild refused the switch |
| Khajanchi 2017 (`17d584a1-3b16-448d-b990-33ad759c4a37`) | `copasi khajanchi2017.cps` | `copasi: not found`; noticed the `.cps` time course is not scheduled for batch runs; switched to the annotated XPP entry, run headless (`xppaut -silent khajanchi2017.ode`) | escalated; envbuild refused the switch |
| Malinzi 2018 (`d2373ef7-22ac-4ff5-b276-629b680f0ce2`) | `COPASI Malinzi2018.cps` | `COPASI: not found`; no other runner annotated; asked for an approved COPASI runtime | escalated, correctly |

envbuild runs the annotation's first entry point when the repo documents nothing else, and treats the rest as the
approved alternatives. The refusals in rows 1 and 2 are an envbuild bug, which we are fixing (see the last section).
But even with it fixed, the order and content of the annotation decide whether a BioModels entry runs.

## What the annotations say, and why each part matters

**1. The first entry point is a licensed or unavailable tool.** BIOMD0000000003 lists MATLAB first (with
`confidence: high`, although nothing ran it), Khajanchi lists COPASI first, and Malinzi lists only COPASI. The schema
says `entry_points` must be exhaustive, which is right, but says nothing about order. A consumer has to start
somewhere, and the first entry is the natural place.

**2. The model the curators verified has no entry point.** These entries ship a COMBINE `manifest.xml` whose
`master="true"` file is the SBML model (`BIOMD0000000003_url.xml`, `Malinzi2018.xml`), plus a SED-ML file
describing the curated simulation experiment. The annotations know this. BIOMD0000000003's notes say *"The
authoritative executable model is SBML ... the SED-ML file specifies the reproducible simulation protocol"*. Yet the
entry points are the auto-generated exports (MATLAB, Octave, Scilab, XPP, COPASI). The exports are BioModels'
conversions, not what was curated.

**3. Some commands are invented or not runnable as written.**
- `sedml-run khajanchi2017.sedml`: no such tool exists. The notes say so: *"a concrete SED-ML-capable runner is not
  specified"*.
- `COPASI Malinzi2018.cps` / `COPASI Malinzi2018.sedml`: `COPASI` is the GUI application's name; the command-line
  executable is `CopasiSE`.
- `xppaut khajanchi2017.ode` opens the XPP GUI, which fails without a display. Run as a batch job it needs `-silent`. The schema's
  "no flags in `command`" rule removes exactly the flag that makes it runnable by a machine.

**4. `language` and `dependencies` describe the export or the curation, not the runtime.** BIOMD0000000003's
`language` is MATLAB. Its only dependency is `COPASI 4.5 Build 20`, the tool the curators used (from
`curation_notes.txt`), under `system`, though nothing in the entry points calls it. Khajanchi's `runtime` and `system` dependencies are both
empty, though its entry points need XPP, Octave or COPASI. A builder reads `dependencies` to know what to install,
so these lists should name what the entry points need.

**5. `confidence` overstates.** `high` on `matlab BIOMD0000000003-matlab.m` and on `xppaut khajanchi2017.ode`
means, by the schema, "verified runnable". Neither was run, and neither runs headless on an open platform as written.

## Proposed changes

Each change is independent and backward compatible. 1–3 matter most.

### 1. Order `entry_points` by "runs unattended on open software"

Keep the list exhaustive, but order it:

1. the curated simulation experiment (SED-ML on the master SBML), through an approved runner (change 2);
2. open-source exports that run headless (Octave, XPP; COPASI's `CopasiSE` when the task is set to run);
3. proprietary or GUI-only exports (MATLAB, the COPASI GUI) last.

*Why:* consumers start from the first entry. The order costs nothing to produce and decides whether the model runs.

### 2. Give the SED-ML experiment a real runner, or say there is none

Emit the SED-ML entry only with a runner from a short list the platform has validated. Until that list exists,
leave the SED-ML entry out of `entry_points` and record it in `notes`. Never emit a command for a tool that does not
exist (`sedml-run`).

*Why:* an invented command looks like an instruction and wastes a build to disprove. Candidates for the list, to
be validated by one envbuild run each before adoption:
- COPASI's own engine (open source, Artistic 2.0) through the BioSimulators COPASI runner, or the `copasi-basico`
  Python package;
- tellurium. Note: our records show `tellurium` 2.2.x imports `tesbml`, which nothing on PyPI provides; the
  `biosimulators_tellurium` benchmark repo failed on it in passes 2–5, and pinning `<2.2.11` did not help. A
  working pin has to be found first.

We propose envbuild runs the candidates and reports back; the annotator then names the winner.

### 3. Write commands a machine can run, including batch-mode flags

Allow, as the one exception to "no flags in `command`", the flags without which a tool cannot run unattended:
`xppaut -silent khajanchi2017.ode`, `octave-cli khajanchi2017-octave.m` (or `octave --no-gui`),
`matlab -batch …`. Alternatively, keep them in `arguments` with a marker such as `required_for_batch: true`, and
consumers will add them.

*Why:* the platform runs models without a person at the keyboard. An entry that opens a window is not runnable.

### 4. Add a small `model_files` block for model-file entries (optional field)

```yaml
execution:
  model_files:
    master: khajanchi2017.xml          # manifest.xml master="true"
    format: SBML Level 2 Version 4
    simulation_experiment: khajanchi2017.sedml   # uniform time course 0-60, 1000 steps
    derived_exports: [khajanchi2017.cps, khajanchi2017.ode, khajanchi2017-octave.m, khajanchi2017-matlab.m]
    reference_result: curation_image.png  # what the curators' run looked like
```

*Why:* this tells consumers which file the model is and which files are BioModels' conversions, without parsing the
manifest again. `reference_result` lets a later check compare a run against the curated figure, a step beyond
"it exited 0".

### 5. Make `language`, `dependencies` and `confidence` describe what runs

- `language` = the master file's format (SBML), not an export's language.
- `dependencies` = what the entry points need (for example `system: [xppaut, octave]`), not the curation tool. The
  curators' COPASI version belongs in `provenance` or `notes`.
- `confidence: high` only for a command something actually ran; otherwise `inferred`.

## Worked example: Khajanchi 2017, revised

```yaml
execution:
  language: {name: SBML, version_constraint: Level 2 Version 4, source: manifest.xml master file}
  dependencies:
    system:
      - {name: xppaut, source: entry_points}
      - {name: octave, source: entry_points}
  model_files: {master: khajanchi2017.xml, simulation_experiment: khajanchi2017.sedml}
  entry_points:
    # (the SED-ML entry goes first, once a runner is on the approved list)
    - command: xppaut -silent khajanchi2017.ode
      purpose: Integrate the XPP export headless; writes output.dat
      source: khajanchi2017.ode
      confidence: inferred
    - command: octave-cli khajanchi2017-octave.m
      purpose: Integrate the Octave export headless
      source: khajanchi2017-octave.m
      confidence: inferred
    - command: CopasiSE khajanchi2017.cps
      purpose: Run the COPASI file; its time-course task must be set to run (it is not in this entry)
      source: khajanchi2017.cps
      confidence: inferred
    - command: matlab -batch khajanchi2017-matlab
      purpose: Run the MATLAB export (proprietary; not available on the platform)
      source: khajanchi2017-matlab.m
      confidence: inferred
  notes: The curated experiment is khajanchi2017.sedml (uniform time course 0-60, 1000 steps). No approved SED-ML
    runner yet, so it has no entry point.
```

## What envbuild is changing on its side

- **Annotated alternatives become usable.** A command counts as grounded when it is one of the annotation's entry
  points, optionally with extra flags (same program, all annotated arguments present). Today only scripts
  (`.py`, `.R`, `.sh` and similar) are recognised, so `.m` and `.ode` commands were refused. This alone would
  probably have let rows 1 and 2 run.
- **Unsupported tools are skipped at the start.** When the first annotated entry names a tool envbuild already treats
  as unsupported (MATLAB, the COPASI GUI), it starts from the first entry it can run instead.
- **A run must show the model simulated.** Exiting 0 is not enough (`cat model.xml` would pass). The SED-ML outputs
  and `reference_result` give that check something concrete to compare against.

## Questions for the annotator group

1. Is the order of `entry_points` meaningful to any other consumer? If so, is "runs unattended on open software
   first" acceptable?
2. Do you prefer batch flags inside `command` (change 3) or a marker in `arguments`?
3. Who owns the approved SED-ML runner list? We suggest envbuild validates and the annotator consumes it.
4. Should the BioModels rule key on `manifest.xml` (any COMBINE archive), or on BioModels provenance only?
