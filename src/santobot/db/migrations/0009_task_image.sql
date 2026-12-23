-- A request may carry a crop of the person's screen: the id of the file, never a path.
ALTER TABLE tasks ADD COLUMN image TEXT;
