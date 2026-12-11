# Companies House

## Purpose

A UK company cannot be registered with a name that Companies House treats as the same as an existing company's, and a name that is merely too like one can be challenged later. This capability checks candidates against the live register the way Companies House compares names, so a name that looks different but is legally the same is caught.

## Requirements

### Requirement: Names are compared the way Companies House compares them

The system SHALL treat a candidate as the same as an existing name when they match under the "same as" rules of Schedule 3 to SI 2015/17: ignoring case, spaces, punctuation and accents; company-type endings such as "Limited", "Ltd", "PLC", "LLP" and "CIC"; endings such as "& Co", "Company", "UK" and web endings such as ".com", ".co.uk", ".net" and ".org"; a leading "The" or "www"; and a trailing "s". It SHALL also treat "&" as "and", "+" as "plus", and numbers as their words (including "to" and "too" as 2 and "for" as 4).

#### Scenario: Web ending ignored
- GIVEN an active company named "Interstellar AI Ltd"
- WHEN the candidate "interstellarai.net" is checked
- THEN the Companies House result is a conflict with that company

#### Scenario: Case and spacing ignored
- GIVEN an active company named "Blue Fern Limited"
- WHEN the candidate "BLUEFERN" is checked
- THEN the Companies House result is a conflict with that company

#### Scenario: "&" and "and" are the same
- GIVEN an active company named "FERN & MOSS LIMITED"
- WHEN the candidate "Fern and Moss" is checked
- THEN the Companies House result is a conflict with that company

#### Scenario: Leading "The", plural and PLC ignored
- GIVEN an active company named "BLUE FERN LTD"
- WHEN the candidate "The Blue Ferns PLC" is checked
- THEN the Companies House result is a conflict with that company

#### Scenario: Same name on a later page of results
- GIVEN the search finds 250 companies and "BLUE FERN LTD" is on the third page of results
- WHEN the candidate "Blue Fern" is checked
- THEN the Companies House result is a conflict with that company

### Requirement: Only live companies conflict

The system SHALL report a conflict only against companies on the register that are not dissolved. Dissolved companies SHALL NOT make a candidate conflict.

#### Scenario: Dissolved company
- GIVEN the only company matching a candidate is dissolved
- WHEN the candidate is checked
- THEN the Companies House result is not a conflict

### Requirement: Near matches are flagged

When no company is the same as the candidate but a live company's name contains the candidate as a whole word, or the candidate contains that company's name as a whole word, the system SHALL report a possible conflict naming that company.

#### Scenario: Name with an extra word
- GIVEN an active company named "Interstellar AI Ltd" and no company the same as "Interstellar AI Labs"
- WHEN the candidate "Interstellar AI Labs" is checked
- THEN the Companies House result is a possible conflict naming "Interstellar AI Ltd"

### Requirement: Unavailable register means manual check

If the register cannot be searched, the system SHALL report the Companies House check as needing a manual check, with a link to search the register for the candidate, rather than reporting it clear.

#### Scenario: Search fails
- GIVEN the Companies House search cannot be reached
- WHEN a candidate is checked
- THEN its Companies House result is "check manually" with a search link

### Requirement: An incomplete search means manual check

If the search finds more companies than can be read, and none of those read is the same as the candidate or a near match, the system SHALL report the Companies House check as needing a manual check, with a link to search the register, rather than reporting it clear.

#### Scenario: Too many matches to read
- GIVEN the search finds 10,000 companies and none of the first 100 is the same as or a near match for the candidate
- WHEN the candidate is checked
- THEN its Companies House result is "check manually" with a search link
