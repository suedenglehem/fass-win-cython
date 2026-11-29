ffmpeg -h full | awk '{if (length($1) > 2) {print $1}}' | sed 's,^\-,,' | less
