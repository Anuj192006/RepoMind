# Demo repository

`flask-3.0.3.zip` is [pallets/flask](https://github.com/pallets/flask) at tag 3.0.3
(commit `c12a5d874c5a014495eb2db8a73f40037bc813ac`), without its images and `.rst` docs.
It is the same commit the eval harness uses. Flask is © Pallets and distributed under the
BSD-3-Clause license, included in the archive as `LICENSE.txt`.

`flask-3.0.3.index.json.gz` is its index, built by `python backend/demo_repo.py`.

To recreate the archive after `python eval/fetch_corpora.py`:

    git -C eval/corpora/flask archive --format=zip --prefix=flask-3.0.3/ \
      -o "$PWD/backend/demo/flask-3.0.3.zip" HEAD -- . \
      ':(exclude)*.rst' ':(exclude)*.png' ':(exclude)*.svg' ':(exclude)*.ico'
