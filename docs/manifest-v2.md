# Manifeste public ColdVault 2 — archives progressives

Ce format s'ajoute au [format 1](manifest-v1.md), qui reste lisible et utilisable.
Aucun déplacement ni conversion implicite des archives existantes n'est effectué.
La sérialisation canonique, les règles de chemins portables et les SHA-256 restent
ceux du format 1. Un outil n'ayant besoin que de `path`, `size` et `sha256` peut
vérifier les fichiers sans les sources ni ColdVault.

## Référence vide

```json
{
  "archive_id": "12345678-1234-4234-8234-123456789abc",
  "categories": ["Famille", "Remy", "Angelique"],
  "created_utc": "2026-12-07T10:00:00Z",
  "files": [],
  "format_version": 2,
  "generation": 1,
  "generation_id": "22345678-1234-4234-8234-123456789abc",
  "name": "Famille",
  "parent_sha256": null,
  "roots": ["Archives"],
  "total_bytes": 0,
  "total_files": 0
}
```

Chaque import comportant des ajouts incrémente `generation`, crée un UUID
`generation_id` et une date UTC, puis référence l'empreinte canonique du manifeste
précédent dans `parent_sha256`. Un import uniquement composé de fichiers identiques
ne crée pas de génération. `archive_id` reste identique sur tous les supports.
L'empreinte du manifeste n'est pas incluse en lui-même : elle figure dans son nom
historique et dans les rapports. Les exports fournissent aussi un fichier `.sha256`.

Les entrées conservent les champs V1 : `path`, `logical_path`, `size`, `sha256`,
`revision`, `mtime_ns`. Au format 2, `path` et `logical_path` sont identiques, par
exemple `Archives/Remy/Photos/2026/vacances.jpg`. Le champ `categories` contient
les noms simples autorisés sous `Archives`. Ils sont configurables, uniques selon
les règles de casse et Unicode du format. En l'absence de ce champ (anciennes
références V2), les catégories sont Famille, Remy, Angelique ; les octets canoniques
de ces références restent inchangés. `revision` indique
la génération d'ajout. Les entrées antérieures restent strictement identiques.
`mtime_ns` reste indicatif et ne remplace jamais une lecture SHA-256.

L'interface importe une sélection de fichiers et dossiers : un dossier sélectionné
conserve son nom et ses descendants, les fichiers sélectionnés arrivent directement
dans la destination. Les descendants d'un dossier déjà sélectionné sont dédupliqués
par chemin de sélection, sans déduplication globale du contenu. Deux sélections
distinctes de même nom ne sont pas fusionnées. Les dossiers vides sont créés, mais
ne font pas partie de l'inventaire des fichiers. Le parcours CLI `--source` conserve
son ancien comportement : importer le contenu, sans le nom du dossier englobant.

L'ajout de catégories publie une nouvelle génération sans recalcul des empreintes
des fichiers. Les catégories précédentes sont conservées. Ce changement est journalisé
et récupérable ; la réplication transporte la configuration avec le manifeste.
Les identifiants d'archive et de support demeurent internes à l'interface, qui affiche
le nom du volume (ou du dossier local pour les essais). Le nom logique conservé dans
le manifeste n'est pas demandé séparément.

## Sur chaque support

```text
Archives/
  Famille/
  Remy/
  Angelique/
Manifestes/
  manifeste.json
  Historique/g000001-<sha256>.json
  Historique/g000002-<sha256>.json
Rapports/<report_id>.json
.coldvault/
  media.json
  operation.lock
  imports/<operation_id>.candidate.json
  imports/<operation_id>.start.json
  imports/<operation_id>.finish.json
  residuals/<uuid>.part
```

Les catégories, l'historique et `Rapports` sont créés à l'initialisation. Seuls les
fichiers dans `Archives/` sont inventoriés comme données ; rapports, manifestes,
journaux et métadonnées des OS restent hors de l'inventaire. Les répertoires système
réservés `.Spotlight-V100`, `.Trashes`, `.fseventsd`, `System Volume Information`,
`$RECYCLE.BIN` sont tolérés à la racine d'un volume autrement vide. ColdVault ne les
ouvre pas et ne les modifie pas. Toute autre donnée utilisateur interdit l'initialisation.

`media.json` conserve le schéma V1, avec un UUID `media_id` différent de `archive_id`.
Il est créé indépendamment pour chaque support, jamais copié lors d'une réplication.
Ce marqueur portable n'est pas une attestation matérielle et ne permet pas de
reconnaître deux clones bruts du même marqueur ; la réplication refuse deux UUID
physiques identiques. Les racines ouvertes sont aussi contrôlées par périphérique/inode
pendant l'opération. Les UUID restent valides après changement du chemin de montage.

## Transaction et reprise

Le journal référence le manifeste candidat complet, l'empreinte de la référence
précédente, les identités, les temporaires autorisés et les dossiers à créer.
Les imports multiples conservent aussi la correspondance de chaque fichier avec
sa source dans le journal local au support (chemins absolus de reprise). Ces chemins
ne figurent jamais dans le manifeste et ne sont pas nécessaires après publication. La copie utilise le même
moteur V1 : fichier temporaire exclusif, calcul du flux source et contrôle de stabilité,
flush/fsync, fermeture, relecture SHA-256, renommage sans remplacement, vérification
du fichier définitif. Un import ne relit pas les anciens fichiers sans rapport avec
ses cibles. Il conserve leurs empreintes déjà validées.

La référence historique immuable est publiée avant le remplacement du seul fichier
`Manifestes/manifeste.json`. Son remplacement emploie `os.replace` relatif à des
descripteurs POSIX, puis une tentative de synchronisation du dossier. Les données
et les fichiers d'historique ne sont jamais remplacés. Un événement de fin clôture
le journal après publication. L'absence de cet événement nécessite une reprise.

La reprise est explicite et exige les identités et le candidat du journal. Les
temporaires sont déplacés vers `residuals` sans suppression ; tous les fichiers
ajoutés déjà publiés sont réellement relus. Un existant différent bloque l'opération.
Un fichier manuel inattendu n'est jamais adopté, même si son contenu est identique.
Après un échec, ne pas retirer les journaux ou changer la référence pour forcer
la validation : restaurer la disponibilité de la source et reprendre l'opération.

Ces mécanismes ne fournissent aucune journalisation à exFAT. Une coupure peut
endommager fichiers ou métadonnées malgré les synchronisations. Conserver des exports
indépendants ; éjecter correctement puis reconnecter et refaire un contrôle complet.

## Contrôles et copies

Les rapports utilisent le schéma V1 et sont propres à `media_id`, `archive_id`,
`generation`, `manifest_sha256`. Un import validé n'est pas un contrôle complet.
Une nouvelle génération rend le précédent contrôle complet historique. Les états
affichés se fondent sur les derniers rapports, pas sur une surveillance permanente.
Un changement manuel est signalé lors d'une vérification : manquant, taille différente,
contenu altéré, illisible ou non référencé. Renommer/déplacer un fichier apparaît comme
un ancien chemin manquant et un nouveau chemin non référencé. Aucune adoption automatique.

La réplication exige un rapport complet conforme de la génération source et un
historique continu, sans opération en attente sur A. La destination est vierge ou
explicitement associée à la même archive avec son propre UUID. Un support initialisé
avec `media-init --manifest <référence de A>` est également accepté. Une archive
logique différente, une divergence ou un retour de génération sont refusés.
Les fichiers absents sont copiés ; les présents sont relus. Le contrôle final de B
précède la publication du manifeste courant. Les manifestes et tout leur historique
sont identiques à ceux de A ; les rapports et identités de supports restent distincts.
Un B ancien subit lui aussi la relecture complète des données existantes.

Pour une référence externe de confiance : `archive-verify --manifest EXPORT.json`.
Cette référence est comparée à celle du support ; aucune génération n'est recréée
à partir des fichiers à vérifier. `tools/verify_manifest.py` fonctionne également
sans installation de ColdVault. Sans référence externe, la référence courante et
sa copie historique sont utilisées, avec leur limite commune face à une altération
simultanée. Les empreintes détectent les erreurs ; elles ne sont pas des signatures.
