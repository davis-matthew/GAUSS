```bash
apptainer build oeis_image.sif docker://mikekben/oeis
apptainer shell oeis_image.sif
git clone https://github.com/oeis/oeisdata.git
python generate_seq_csv.py oeisdata/
```
-> substitute github token in collect_repos

```bash
python collect_repos.py
python search_repos.py
```