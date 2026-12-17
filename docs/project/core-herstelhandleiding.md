# CORE-herstelhandleiding voor Windows

Met deze handleiding herstel je de lokale ontwikkelomgeving op een nieuwe Windows-laptop. De NAS en de accounts voor OneDrive, GitHub en Jira moeten nog beschikbaar zijn.

**Nieuwe laptop?** Ga naar [Nieuwe laptop](#nieuwe-laptop) zodra je de back-up, de sleutel en de SSH-wachtzin hebt. Gebruik bij verlies van de oude laptop een nieuw SSH-sleutelpaar.

## Voorbereiden op de huidige laptop

1. Open met Win+R de map `%USERPROFILE%\AppData\Local\CORE-Herstelsleutel`. Bewaar **CORE.key** als beveiligde bijlage of de volledige tekst als beveiligde notitie in een wachtwoordmanager die ook zonder deze laptop toegankelijk is. Controleer op een tweede apparaat. Deel de sleutel nooit via chat. Bewaar ook je bestaande SSH-wachtzin apart.
2. Controleer in OneDrive **via de browser** of CORE-Herstel een recent .enc-bestand, LEESMIJ.md, Herstel.ps1, Backup.ps1, Start-CORE.ps1 en CORE-Backup.cmd bevat. Bewaar desgewenst een tweede kopie van deze map op een afgeschermde NAS-share. Zet CORE.key er nooit bij.
3. Bereken op de vertrouwde laptop in de back-upmap de SHA256-hash met `Get-FileHash .\Herstel.ps1`. Bewaar de hash bij de sleutel en vergelijk hem vóór herstel. Voer geen gewijzigd script uit.

## Wat zit erin?

De momentopname bevat de lokale Git-bundel met refs, code, AGENTS.md en zes projectskills, de lokale .env, het Windows PowerShell-profiel, known_hosts en het SSH-sleutelpaar id_ed25519. Alleen het .enc-bestand bevat deze gegevens. AES-256-GCM met een willekeurige sleutel van 32 bytes, een nieuwe nonce per archief en authenticatie vóór uitpakken.

De NAS blijft de plek waar de wrapper draait. Dit is geen back-up van Docker-volumes, databases, losse NAS-exports, NAS-secrets buiten de lokale .env, Jira, chats, accounts of software. Regel NAS-data apart via een database-export en een versleutelde NAS-back-up naar een ander apparaat of cloud. Controleer vooral niet-gevolgde projectbestanden op de NAS.

## Nieuwe laptop

Meld je aan bij OneDrive en download CORE-Herstel volledig. Controleer de scripts. Installeer in PowerShell zo nodig:

```powershell
winget install -e --id Git.Git
winget install -e --id Python.Python.3.13
winget install -e --id Microsoft.PowerShell
```

Open **PowerShell 7.4 of hoger**. Start in de gedownloade map. Gebruik een nieuwe lokale bestemming buiten synchronisatiemappen.

```powershell
Set-Location "$env:OneDrive\CORE-Herstel"
Get-FileHash .\Herstel.ps1
$d = "$HOME\CORE-teruggezet"
.\Herstel.ps1 -Destination $d
```

Plak de bewaarde sleutel in de afgeschermde prompt. Standaard wordt het nieuwste archief gekozen. Voor een oudere kopie voeg je `-Archive .\CORE-20261217-174224.enc` toe. Bij een fout eerst de sleutel en de download controleren. De uitgepakte map bevat geheimen.

### Lokale repository

Voer deze stappen alleen uit bij een nieuwe installatie. Stop bij fouten. Open de map daarna als project in Codex.

```powershell
$r = 'C:\Development\core-platform'
if (Test-Path $r) { throw 'Bestaande repository eerst controleren' }
New-Item -ItemType Directory -Force C:\Development | Out-Null
git clone "$d\core.bundle" $r
if ($LASTEXITCODE) { throw 'Klonen mislukt' }
git -C $r remote set-url origin https://github.com/hugcoding/core-platform.git
git -C $r check-ignore -q .env
if ($LASTEXITCODE) { throw 'Controleer .gitignore' }
Copy-Item "$d\config\.env" "$r\.env" -Confirm
git -C $r status -sb
git -C $r fetch origin
git -C $r status -sb
```

Meld je zo nodig opnieuw aan bij GitHub. Controleer verschillen voordat je wijzigingen ophaalt. De lokale .env kan productiewaarden bevatten. Start geen lokale services met deze instellingen.

### NAS en SSH

Verbind Windows met de vertrouwde NAS als hugo. Controleer de servervingerafdruk via een vertrouwde bron. Hergebruik het sleutelpaar alleen als je oude laptop veilig is. Bij verlies of diefstal de oude publieke sleutel op de NAS intrekken, een nieuw paar maken en de betrokken geheimen vervangen.

```powershell
Test-Path '\\NAS\docker\nas-stack\tools\windows\core.cmd'
New-Item -ItemType Directory -Force "$HOME\.ssh" | Out-Null
foreach ($n in 'id_ed25519','id_ed25519.pub','known_hosts') {
  if (!(Test-Path "$HOME\.ssh\$n")) { Copy-Item "$d\ssh\$n" "$HOME\.ssh\$n" }
}
ssh hugo@nas exit
```

Bij bestaande bestanden eerst de sleutelparen vergelijken. Bij publickey-fout controleer of de publieke sleutel op één regel in `\\NAS\home\.ssh\authorized_keys` staat. Bewaar bestaande sleutels. De privésleutel blijft lokaal.

### Wrapper en eindcontrole

Open **Windows PowerShell 5.1**. OneDrive kan het profiel al hebben teruggezet. Controleer het profiel vóór laden. Bij een bestaand profiel zonder core voeg je uitsluitend de gecontroleerde functie core uit de reservekopie toe.

```powershell
$d = "$HOME\CORE-teruggezet"
if (!(Test-Path $PROFILE)) {
  New-Item -ItemType Directory -Force (Split-Path $PROFILE) | Out-Null
  Copy-Item "$d\profiel\Microsoft.PowerShell_profile.ps1" $PROFILE
}
notepad $PROFILE
```

Als lokaal beleid het toestaat en Restricted het profiel blokkeert, gebruik dan `Set-ExecutionPolicy RemoteSigned -Scope CurrentUser`. Voer na controle uit:

```powershell
. $PROFILE
Get-Command core
python --version
core doctor
core jira auth
core git status
core runtime status
core runtime health
```

Bij dubious ownership alleen voor de gecontroleerde eigen NAS-repository de door Git getoonde uitzondering gebruiken. Bij Jira 503 eerst de beschikbaarheid controleren. Log in Codex opnieuw in en koppel GitHub en Atlassian. Controleer SCRUM. Verwijder de uitgepakte herstelmap na controle.

## Nieuwe momentopname

Na wijzigingen in SSH, profiel, .env of belangrijke commits voer je in PowerShell 7 vanuit CORE-Herstel `.\Backup.ps1` uit. Het script verwacht de oorspronkelijke paden en een schone Git-werkmap. Op een nieuwe laptop eerst de oorspronkelijke CORE.key uit de wachtwoordmanager terugzetten in de hierboven genoemde lokale sleutelmap. Controleer de OneDrive-upload. Houd meerdere versies en test periodiek herstel in een nieuwe map. Bij Windows-aanmelding wordt maximaal eenmaal per kalenderdag een versie gemaakt. De naam bevat datum, tijd en Git-commit. Er wordt niets automatisch gewist. Bij open Git-wijzigingen stopt het script. Controleer %USERPROFILE%\AppData\Local\CORE-Backup\status.log en maak na het vastleggen van wijzigingen handmatig een versie. Bij continu ingelogd blijven is er geen nieuwe trigger. Voor uitschakelen verwijder je CORE-Backup.cmd uit shell:startup. Op een nieuwe laptop moet je dit opnieuw instellen.


### Automatische versies op een nieuwe laptop activeren

Na het handmatige herstel en controle van de scripts, met PowerShell 7.4+ vanuit CORE-Herstel (pas bij afwijkende OneDrive-paden eerst de scripts aan):

```powershell
$l = "$HOME\AppData\Local\CORE-Backup"
New-Item -ItemType Directory -Force $l | Out-Null
Copy-Item .\Start-CORE.ps1,.\Backup.ps1 $l
Join-Path $PSHOME 'pwsh.exe' | Set-Content "$l\runtime.txt"
Copy-Item .\CORE-Backup.cmd ([Environment]::GetFolderPath('Startup'))
.\CORE-Backup.cmd
Get-Content "$l\status.log" -Tail 1
```

De automatische taak gebruikt een lokale kopie van de scripts. Controleer na de volgende aanmelding of het logboek een recente OK-regel bevat en of het nieuwe archief ook in OneDrive op het web staat.

## Wanneer is het herstel geslaagd?

| Controle | Verwacht resultaat |
| --- | --- |
| Lokale repository | De projectmap opent in Codex en Git toont de verwachte branch. |
| Wrapper | Get-Command core toont een functie. |
| core doctor | Configuration check en Secrets check geven OK. |
| core jira auth | Jira bevestigt het juiste account. |
| core git status | De NAS-repository is leesbaar. Controleer losse bestanden voordat je iets wijzigt. |
| core runtime status en health | De NAS geeft de verwachte services en hun gezondheid terug. |

De lokale Git-kopie en de NAS-repository zijn aparte werkmappen. De wrapper gebruikt de NAS. Bij een afwijking controleer je eerst op welke machine de opdracht draait.
