# ColdVault

Application hors ligne pour constituer progressivement des archives sur HDD,
puis créer une seconde copie contrôlée. Les fichiers restent accessibles avec
Finder, Windows Explorer ou un gestionnaire de fichiers Linux.

Python ≥ 3.12. Le moteur ne dépend que de la bibliothèque standard ; l'interface
française utilise PySide6-Essentials. Aucun compte cloud, compression ou conteneur
propriétaire n'est nécessaire pour lire les données.

## Utiliser l'application

Sur macOS, ouvrir `dist/ColdVault.app` après sa construction.
L'accueil présente chaque disque par son **nom de volume, son nombre de fichiers
et sa taille**, puis l'arborescence du contenu de `Archives`. Les modifications
passent par les actions contrôlées de ColdVault, sans édition directe des fichiers.
Les disques connectés ayant une archive à leur racine sont retrouvés automatiquement,
ainsi que les dossiers locaux déjà utilisés. Les identifiants restent internes.

Trois actions principales :

1. **Nouvelle archive** : choisir un disque ou un dossier vide. Aucun nom d'archive
   supplémentaire n'est demandé. Configurer les catégories souhaitées : Famille,
   Remy et Angelique sont proposées par défaut. Le bouton **Créer l'archive**
   initialise directement l'arborescence, sans confirmation supplémentaire ni formatage. Choisir un dossier local contenant
   déjà une archive permet également de le retrouver dans l'application.
2. **Ajouter des fichiers** : dans le premier explorateur, sélectionner plusieurs
   fichiers et dossiers avec Cmd/Ctrl ou Maj. Pour réunir des éléments de différents
   emplacements, utiliser **Garder cette sélection et parcourir un autre dossier**.
   Cliquer sur **Suivant**, choisir une catégorie dans la liste, puis un dossier
   dans l'arborescence du second explorateur. **Nouveau dossier…** crée un dossier
   vide et le sélectionne sans masquer ses parents. Cliquer sur **Importer** lance
   directement l'analyse puis la copie et la vérification, sans récapitulatif à valider.
   Les identiques vérifiés sont ignorés ; les conflits bloquent l'import sans écrasement.
   Le bilan distingue, par exemple, « 5 / 8 fichiers importés » et
   « 3 / 8 fichiers identiques (ignorés) ». **Annuler** se trouve immédiatement à gauche
   de **Suivant** ou **Importer**, à droite ; **Précédent** reste à gauche.
3. **Vérifier l'archive** : relire tous les fichiers contre la référence existante,
   même sans les sources originales. Une case facultative permet de déclarer une
   éjection/reconnexion réellement effectuée. Le rapport détaillé est affiché et
   enregistré automatiquement dans `Rapports`.

Les dossiers sélectionnés conservent leur nom : sélectionner `Photos` puis viser
`Archives/Famille` crée `Archives/Famille/Photos/...`. Les fichiers sélectionnés
se placent directement dans le dossier cible. Les dossiers vides sélectionnés sont
également créés. Une sélection d'un dossier et de l'un de ses enfants n'importe
pas deux fois cet enfant. Deux sources distinctes de même nom sont signalées ;
elles ne sont jamais fusionnées silencieusement.

Le bouton **Catégories…**, au-dessus de l'arborescence ou dans l'assistant,
permet d'ajouter des catégories à une archive existante. Les anciennes catégories
restent conservées. La configuration choisie devient aussi la proposition pour
les prochaines archives. Elle est enregistrée dans le manifeste et suit les copies.

Après interruption, relancer **Ajouter des fichiers** reprend le candidat
journalisé avec les sources sélectionnées précédemment. Ces sources doivent rester
accessibles. Aucun fichier partiel n'est déclaré archivé ; le dernier manifeste
publié reste la référence. Les temporaires résiduels ne sont jamais effacés automatiquement.

## Déplacer, supprimer et restaurer

Dans l'arborescence principale, sélectionner des fichiers ou dossiers (Cmd/Ctrl ou
Maj pour une sélection multiple), puis utiliser **Déplacer…** ou **Supprimer…**.
Ces actions sont également accessibles au clic droit. Les catégories elles-mêmes
sont protégées ; sélectionner leur contenu pour l'organiser.

**Déplacer…** ouvre l'arborescence de destination, avec choix de catégorie et
création de sous-dossiers. Les dossiers sélectionnés gardent leur nom. Un chemin
déjà présent, une destination à l'intérieur du dossier déplacé ou une collision
de noms bloque l'opération : aucun remplacement ni fusion silencieuse.

**Supprimer…** demande confirmation puis déplace la sélection dans la corbeille du
support. Ce n'est pas un effacement définitif : ces données occupent encore de
l'espace, mais disparaissent du contenu actif et du manifeste courant.
**Corbeille…** permet de restaurer la sélection à son emplacement d'origine ou via
**Restaurer vers…** dans un autre dossier. Un existant n'est jamais écrasé.
La corbeille est propre à chaque disque et ne dépend pas des sources originales.

Chaque opération réussie publie automatiquement une nouvelle génération du
manifeste et conserve les anciennes références. Les fichiers concernés sont relus
et comparés à leurs empreintes déjà enregistrées ; les fichiers sans rapport avec
l'opération ne sont pas recalculés. L'archive est alors modifiée depuis son dernier
contrôle complet. Un fichier inconnu, manquant ou altéré bloque son déplacement
ou sa suppression contrôlée : vérifier l'archive pour examiner la différence.

Une interruption conserve le journal et les données, qui peuvent déjà se trouver
à leur nouvel emplacement alors que l'ancien manifeste reste la référence.
Le bouton **Reprendre l'opération** termine la modification avant les autres
écritures. Une interruption après publication reprend la même génération, sans
créer une seconde modification. L'ancienne référence ne garantit pas que tous les
anciens chemins sont encore accessibles pendant une opération en attente.

## Seconde copie

La fonction **Archive → Créer / actualiser une copie…** reste disponible dans le
menu, séparément des trois actions principales. Sélectionner A entièrement vérifié,
puis B vide. B reçoit sa propre identité et la même référence de données.
Sur une copie déjà associée, seuls les fichiers absents sont copiés ; les fichiers
présents sont relus. Une reprise nécessite la case explicite dans le récapitulatif.
Une copie corrompue est signalée, jamais écrasée automatiquement.
Les changements contrôlés de A sont suivis lors de l'actualisation : les fichiers
déplacés sont réutilisés sur B lorsque leur filiation le permet, et les anciens
fichiers retirés ou remplacés sont conservés dans la corbeille de B. Seule une
filiation commune validée autorise ces changements ; des fichiers inattendus sur B
ou une branche divergente bloquent la copie. Le plan annonce ces actions avant exécution.

Après écriture réelle sur HDD, éjecter proprement, débrancher puis reconnecter et
refaire une vérification complète. Un contrôle immédiat ne prouve pas une persistance
après coupure ; exFAT ne dispose pas de journalisation.

## Essai local

Créer un dossier `ColdVault-Test` contenant deux dossiers vides `A` et `B`, ainsi
que des sources jetables (quelques documents et photos copiés pour l'essai).
Créer l'archive dans A, configurer une catégorie Enfants, sélectionner à la fois un
fichier et un dossier, puis importer dans cette catégorie. Réimporter la même
sélection doit proposer les identiques à ignorer. Modifier une source puis réanalyser
au même emplacement doit signaler un conflit, sans modifier l'archive.

Vérifier A, créer B avec le menu Archive, vérifier B. Ajouter ensuite un fichier à A,
revérifier A et actualiser B : seul le nouveau fichier doit être à copier.
Pour tester la détection d'erreurs, modifier uniquement une copie jetable dans B,
puis relancer sa vérification. Pour tester la reprise, annuler un import pendant
la copie, puis relancer Ajouter des fichiers.

Ce test sur dossiers locaux ne valide pas les particularités d'exFAT ou du boîtier
USB. Les tests automatisés du dépôt utilisent exclusivement des fichiers temporaires,
jamais les HDD réels. Les contrôles Windows/Linux restent à exécuter sur leurs OS.

## Installer, tester et construire

```sh
uv sync --locked --extra gui --group dev
uv run --extra gui coldvault-gui
uv run --extra gui pytest -q
uv run ruff check .
uv run ruff format --check .
```

Pour les tests Qt sans écran, définir `QT_QPA_PLATFORM=offscreen` (sous PowerShell :
`$env:QT_QPA_PLATFORM = 'offscreen'`). Construction native avec PyInstaller :

```sh
uv sync --locked --extra gui --group dev --group build
uv run --extra gui --group build pyinstaller --noconfirm ColdVault.spec
```

Voir le [packaging natif](docs/distribution.md). Les paquets Windows/Linux doivent
être construits sur leurs OS ; le bundle macOS local n'est pas notarisé.

## CLI et références indépendantes

La CLI utilise le même moteur de copie et de vérification :

```sh
uv run coldvault archive-init --destination /Volumes/FAMILLE_A \
  --category Famille --category Remy --category Angelique --category Enfants

# Sans --execute, affiche seulement le plan. Conserve le nom de chaque sélection.
uv run coldvault archive-import --destination /Volumes/FAMILLE_A --media-id UUID-A \
  --item /Users/moi/Photos --item /Users/moi/note.txt --target Archives/Famille --execute

uv run coldvault archive-verify --destination /Volumes/FAMILLE_A --media-id UUID-A
uv run coldvault archive-replicate --source /Volumes/FAMILLE_A --source-media-id UUID-A \
  --destination /Volumes/FAMILLE_B --execute
```

`archive-categories` accepte la liste complète de catégories, existantes comprises.
`archive-resume --destination CHEMIN --media-id UUID` reprend une sélection interrompue.
L'option `archive-import --source DOSSIER` conserve le parcours CLI d'import du
**contenu** d'un dossier, sans son nom englobant.

Pour conserver une référence hors des HDD, `archive-export --destination CHEMIN
--media-id UUID --output DOSSIER` exporte le manifeste, son historique, son empreinte
et les rapports dans un dossier indépendant existant. Une vérification peut utiliser
cette référence avec `archive-verify --manifest EXPORT.json`. Le lecteur autonome
`python3 tools/verify_manifest.py EXPORT.json RACINE_ARCHIVE` fonctionne sans installer
ColdVault. Les rapports restent accessibles directement dans Finder.

Le [format public du manifeste](docs/manifest-v2.md) documente les identités,
les références et la reprise. L'[audit initial et le plan](docs/evolution-v2.md)
expliquent les primitives réutilisées. Les anciennes commandes CLI et le lecteur de
format 1 restent disponibles ; aucun outil V1 n'est présenté dans l'interface.

## Limites de sécurité

Les empreintes SHA-256 détectent les erreurs, sans constituer des signatures.
Conserver une référence indépendante. Le marqueur UUID distingue les supports
initialisés séparément, sans être une attestation matérielle. L'application refuse
liens et chemins non portables, conserve les sources originales et n'efface jamais
définitivement les données archivées. Les changements de chemins et de référence
exigent une action utilisateur explicite ou la réplication de changements déclarés.
Aucune réparation automatique ni adoption de fichiers inattendus n'est effectuée.
