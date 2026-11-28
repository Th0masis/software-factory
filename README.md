# Software Factory

Python CLI pro řízení vývojových jobů s Copilot CLI. Factory vytvoří job, připraví
specifikaci a testy, spustí build agenty ve worktree cílového projektu a provede Gate
před review.

## Požadavky

- Windows / PowerShell
- Git
- Python 3.12 nebo novější
- [uv](https://docs.astral.sh/uv/)
- Přihlášený Copilot CLI (`copilot`)
- Konfigurace cílového Git repozitáře

Copilot CLI musí být dostupný v `PATH`. Modely a rozpočty jednotlivých profilů jsou
nastavené v kořenovém souboru [`config.json`](config.json).

## Instalace

Spusť příkazy z kořenového adresáře factory:

```powershell
cd C:\cesta\k\software-factory
uv sync
```

Pro ověření CLI:

```powershell
uv run factory --help
```

Výstupy všech příkazů jsou ve formátu JSON. CLI se spouští vždy z kořenového adresáře
factory, protože tam načítá `config.json`, `jobs/` a `worktrees/`.

## Připravení cílového projektu

V cílovém Git repozitáři musí existovat `.factory\project.json`:

```json
{
  "project": "my-app",
  "remote": "origin",
  "base_branch": "main",
  "pr_target": "main",
  "checks": ".factory/checks.py",
  "mode": "direct",
  "push": "orchestrator"
}
```

- `project` — stabilní ID projektu používané ve jménech jobů.
- `remote` — Git remote, který Factory načítá.
- `base_branch` — výchozí větev a cílová větev pro PR.
- `pr_target` — nepovinný cíl PR; výchozí je `base_branch`.
- `checks` — nepovinná cesta ke Gate kontrole.
- `.factory\protected.txt` — nepovinný seznam cest chráněných před změnami Buildera.

Gate může navíc použít Factory-owned adaptér zadaný při přípravě kontroly projektu:

```powershell
uv run factory project checks propose --project C:\cesta\k\mojemu-projektu
```

Návrh schválení vytvoří nebo upraví soubor kontrol:

```powershell
uv run factory project checks approve `
  --project C:\cesta\k\mojemu-projektu `
  --proposal C:\cesta\k\navrh.json `
  --approve
```

## Jak vytvořit a spustit job

Níže je ukázka hlavního workflow. `<JOB_ID>` se vezme z výstupu příkazu `job new`;
vždy použij cestu k souboru, nikoli text zadání vložený přímo do CLI.

### 1. Vytvoření jobu

```powershell
uv run factory job new `
  --project C:\cesta\k\mojemu-projektu `
  --title "Přidat ověřování hesla"
```

Příkaz vytvoří nový metadata-only job ve stavu `DRAFT_SPEC`. Existující větve ani
worktree se zatím nevytváří.

### 2. Kontrola jobů

```powershell
uv run factory job list
uv run factory job status <JOB_ID>
```

### 3. Registrace schválené specifikace

```powershell
uv run factory job prepare <JOB_ID> `
  --stage spec `
  --path C:\cesta\k\approved-spec.md `
  --scope C:\cesta\k\scope.json `
  --approve
```

Soubor scope může omezit povolené cesty změn pro daný job. U workflow 2 toto schválení
může automaticky spustit Test Author, takže výsledek `test_author` zkontroluj ve výstupu.

### 4. Připojení připravené větve

Nejprve člověk vytvoří nebo vybere existující lokální branch. Factory ji nevytváří,
nemaže ani neresetuje:

```powershell
git switch -c feature/approved-job
uv run factory job worktree attach <JOB_ID> --branch feature/approved-job
```

`worktree attach` také zaznamená aktuální `base_sha`. V případě přerušení lze stav
ověřit a opravit:

```powershell
uv run factory job worktree repair <JOB_ID>
```

### 5. Schválení Test Author manifestu

```powershell
uv run factory job prepare <JOB_ID> `
  --stage tests `
  --path C:\cesta\k\tests.json `
  --approve
```

Pokud je potřeba spustit Test Author znovu:

```powershell
uv run factory job test-author restart <JOB_ID> `
  --discard-manifest C:\cesta\k\discarded-manifest.json `
  --approve
```

### 6. Inicializace a plán slice

```powershell
uv run factory job initialize <JOB_ID> --profile build-standard

uv run factory job prepare <JOB_ID> `
  --stage plan `
  --path C:\cesta\k\plan.md `
  --init-script C:\cesta\k\init-script.ps1 `
  --approve
```

Profil musí existovat v `config.json`. V repozitáři jsou připravené například
`build-low` a `build-standard`.

### 7. Spuštění Buildera

```powershell
uv run factory job run <JOB_ID> --profile build-standard
```

Každé spuštění vytváří run artifact s logem, usage a session exportem.
Agent pracuje pouze ve worktree jobu a nesmí pushovat ani vytvářet PR.

### 8. Gate

```powershell
uv run factory job gate <JOB_ID> `
  --base <BASE_SHA> `
  --mode fast
```

Módy Gate:

- `fast` — rychlá kontrola změn.
- `full` — úplná sada Gate kontrol.
- `--slice <SLICE_ID>` lze použít u slice Gate.

Gate vrací `PASS`, `PASS_WITH_EXCEPTION` nebo `FAIL` a zapisuje report do adresáře
jobu. Exit code Gate je `0` pro PASS / PASS_WITH_EXCEPTION a `1` pro FAIL.

### 9. Gate review a administrativní přechody

```powershell
uv run factory job gate-review approve <JOB_ID> `
  --stage slice `
  --slice <SLICE_ID> `
  --reason "Slice review approved" `
  --approve

uv run factory job gate-review approve <JOB_ID> `
  --stage final `
  --reason "Final review approved" `
  --approve
```

Administrativní eskalace:

```powershell
uv run factory job transition <JOB_ID> NEEDS_HUMAN --reason "Vyžaduje ruční zásah"
uv run factory job resume <JOB_ID> --reason "Problém byl vyřešen"
uv run factory job transition <JOB_ID> FAILED --reason "Neřešitelná chyba"
```

Po skončení review může publikovat změny a PR pouze člověk.

## Další příkazy

```powershell
# Baseline Gate / výjimka
uv run factory job baseline run <JOB_ID>
uv run factory job baseline approve-exception <JOB_ID> `
  --attempt <ATTEMPT_ID> `
  --test <TEST_ID> `
  --reason "Test je záměrně stabilní výjimka" `
  --approve

# Autoritativní události jobu
uv run factory job journal inspect <JOB_ID>

# Správa worktree
uv run factory job worktree repair <JOB_ID>
uv run factory job worktree release <JOB_ID>
```

## Konfigurace profilů

Ukázka profilu v `config.json`:

```json
{
  "profiles": {
    "build-standard": {
      "agent": "builder",
      "model": "claude-sonnet-5.5",
      "effort": "high",
      "context": "default",
      "max_ai_credits": 400
    }
  }
}
```

Povolena `effort`: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`.
Povolena `context`: `default`, `long_context`.

## Exit kódy

- `0` — příkaz uspěl.
- `1` — Factory/Gate/test Author chyba nebo Gate FAIL.
- `2` — neplatná konfigurace nebo argumenty.
- `3` — job vyčerpal povolené pokusy Gate.

## Testování

```powershell
uv run python -m unittest discover -s tests -v
uv run python -m compileall -q factory tests
git diff --check
```

## Další dokumentace

- [Návrh aplikace](design.md)
- [Dokumentace a implementační kontrakty](docs/README.md)
