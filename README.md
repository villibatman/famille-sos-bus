# Famille SOS : horaires de bus découpés

Chaque nuit, GitHub lance `build.py` : il découpe les horaires officiels des réseaux de bus
trop gros pour être lus d'un coup, pour que l'appli Famille SOS n'en lise que quelques Ko par arrêt.

- Les fichiers sont dans la release **donnees** (un fichier `.bin` par réseau + `index.json`).
- `derniere-nuit.txt` dit quand ça a tourné pour la dernière fois.
- Pour lancer à la main : onglet **Actions** → « Horaires de bus (chaque nuit) » → **Run workflow**.

Aucune donnée personnelle ici : seulement des horaires publics.

**Données** : [transport.data.gouv.fr](https://transport.data.gouv.fr), réseaux de transport publics
de France, sous licence [ODbL](https://opendatacommons.org/licenses/odbl/). Les fichiers publiés
ici en sont dérivés et restent sous la même licence.

© Kélyann Broyard pour le code.
