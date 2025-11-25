Add rakshits remote
```
git remote add upstream https://gitlab.rakshitmittal.net/mbse/msdl/pythonpdevs.git
```

If now the repo is updated some time
```
git fetch upstream
git checkout mosis25
git merge upstream/mosis25
```
Then fix the merge if there are any conflicts commit them and finally
```
git push origin mosis25
```
