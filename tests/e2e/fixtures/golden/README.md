# wordfreq

wordfreq reports the most frequent words in a text: how many times each word appears, most frequent first, with
equal counts in alphabetical order. Words are compared without regard to case, and an apostrophe inside a word
keeps it whole ("don't" is one word).

## Running it

Read a file, or standard input when no file is given:

```
python -m wordfreq book.txt
cat book.txt | python -m wordfreq
```

Options:

```
python -m wordfreq book.txt --top 5          # the five most frequent words (10 by default)
python -m wordfreq book.txt --min-length 4   # only words of four letters or more
python -m wordfreq book.txt --json           # a JSON array of {"word": ..., "count": ...}
```

A file that can't be read, or an option that isn't a whole number of at least 1, exits with status 2.

## As a library

```
from wordfreq import top_words
top_words("the cat and the hat", n=2)   # [("the", 2), ("and", 1)]
```

## Tests

```
python -m pytest
```
