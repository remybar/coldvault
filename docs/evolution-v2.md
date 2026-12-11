# Audit V1 et évolution progressive

## Réutilisation

`io.Tree`, `hash_file`, `_transfer`, `_inspect`, `media_lock`, `Control`, `Report`
et les workers/dialogues Qt assurent déjà la copie exclusive, les empreintes, la
stabilité des sources, les chemins portables, l'identité et la progression.
La vérification indépendante des sources, les exports et les parcours V1 restent disponibles.

## Adaptations et manques

La V1 conserve toutes les versions dans `data/NNNNNN/alias`. Sa préparation relit
les sources et exige toutes les anciennes racines. Elle ne permet ni constitution
sur disque vide, ni import autonome, ni manifeste courant, ni réplication HDD→HDD.
Son journal est lié à une copie V1. Un service supplémentaire orchestre les imports
et réplications sans remplacer les primitives de sécurité.

Le format 2 conserve les champs publics V1, mais impose `path = logical_path =
Archives/{catégorie configurée}/...`. Les fichiers sont additifs, jamais remplacés.
L'identité physique reste dans `.coldvault/media.json`, hors manifeste. Chaque
manifeste possède génération, generation_id, date, archive_id, parent_sha256 et empreinte canonique ;
son nom historique contient génération et empreinte. Le manifeste ne contient
aucun chemin source, nom de volume ou identifiant physique.

## Compatibilité

Aucune migration implicite : les archives V1 restent lisibles et leurs anciennes
opérations restent disponibles. Le parcours progressif exige un format 2. Déplacer
manuellement une archive V1 vers Archives ne constitue pas une migration valide.
Le lecteur autonome est adapté aux deux formats. Conserver une référence exportée
indépendamment du disque : une empreinte n'est pas une signature d'authenticité.

## Étapes

1. Étendre la validation aux deux formats, créer les trois catégories et génération vide.
2. Analyser seulement chaque nouvelle source, présenter nouveaux/identiques/conflits,
   copier et vérifier les ajouts, conserver les anciens SHA-256.
3. Publier l'historique immuable avant remplacement du manifeste courant ; journal
   récupérable et reprise explicite, aucun fichier inattendu adopté automatiquement.
4. Vérifier intégralement contre la génération de référence ; rapports par support.
5. Répliquer une génération contrôlée, vérifier B avant publication, conserver les
   identités distinctes et contrôler la filiation lors des actualisations.
6. Intégrer à l'accueil Qt, exposer les opérations CLI, tester sur dossiers temporaires.

## Durabilité et utilisation

Le journal et l'historique permettent de reprendre une opération interrompue ; ils
ne donnent pas de journalisation à exFAT. Le remplacement du seul manifeste courant
utilise un renommage atomique lorsque le système de fichiers le permet, précédé de
flush/fsync et de la publication de la référence historique. Une panne peut encore
endommager les métadonnées exFAT. Les fichiers de données et historiques ne sont
jamais écrasés. Les résidus temporaires sont conservés hors Archives à la reprise.
Le marqueur UUID distingue les supports initialisés par ColdVault, pas deux clones
bit à bit du même marqueur. L'initialisation exige un dossier vide choisi et confirmé ;
elle ne formate jamais le disque. Tester ensuite l'éjection/reconnexion réelle sur
les OS et supports cibles, sans confondre déclaration utilisateur et preuve matérielle.


## Simplification de l'interface

L'accueil liste désormais les supports physiques par leur nom de volume, nombre de
fichiers et taille. L'explorateur en lecture seule remplace les détails techniques.
Trois actions principales : nouvelle archive, ajouter des fichiers, vérifier.
Le nom logique et les identifiants restent internes ; les outils V1, l'ouverture
manuelle et l'export ne sont plus des boutons de l'interface. La réplication reste
accessible dans le menu Archive ; les primitives CLI existantes restent disponibles.

La sélection multiple conserve les noms des dossiers et peut réunir plusieurs
emplacements. La destination est choisie dans un explorateur limité à une catégorie,
avec création explicite de dossiers vides. Les catégories sont configurables à la
création et extensibles ensuite, dans le manifeste. Les références antérieures
sans champ categories conservent leurs octets canoniques et leur empreinte.
La découverte des volumes est en lecture seule et ne calcule aucun SHA-256 de données.


## Organisation contrôlée de l'archive

Les opérations explicites de déplacement et de suppression étendent désormais
le modèle additif : chaque nouvelle référence décrit ses changements, sans modifier
les références historiques. `evolution.py` valide ces transitions et `mutations.py`
orchestre les renommages exclusifs, la corbeille et les restaurations récupérables.
Les anciens manifestes sans changements déclarés conservent leur empreinte.
L'actualisation d'une copie suit uniquement la filiation commune ; les anciennes
données de B sont conservées avant publication des nouvelles. Aucune suppression
manuelle dans les sources ne déclenche ces opérations.
