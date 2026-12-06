const express = require('express');
const router = express.Router();

const auth = require('../middleware/auth');
const { getStoredGame, getGamesOnDate } = require('../services/curlingApi');
const db = require('../db/db');

const inFlight = new Map(); // gameId -> timestamp started, keeps track of how long this attempt has taken
const RETRY_AFTER_MS = 20 * 1000;// give up on a job after 10 min 10 * 60 * 1000; 

// testing for Flask
const axios = require('axios');

function shouldTrigger(gameId) {
  const started = inFlight.get(gameId);
  if (started && Date.now() - started < RETRY_AFTER_MS) { //dont trigger pipeline if time - started time less than retry 
    return false;
  }
  inFlight.set(gameId, Date.now());
  return true;
}

// async function triggerPipeline(gameId) {
//   console.log(`would trigger CV pipeline for ${gameId}`); 
// }

// added to test for Flask
async function triggerPipeline(gameId) {
  await axios.post(
    `${process.env.CV_URL}/games/${encodeURIComponent(gameId)}/run`,
    null,
    { params: { upload: true, max_images: 5 } }  // TEMPORARY quick test; becomes { upload: true }
  );
}

router.get('/game', auth, async (req, res) => {
  const gameId = req.query.gameId;

  try {
    const response = await getStoredGame(gameId);

    const gameData = response.data;

    //const file = path.join(__dirname, 'exampleGame.json'); //testing
    // const gameData = JSON.parse(fs.readFileSync(file, 'utf8')); //testing
    const gameDataJson = JSON.stringify(gameData).replace(/</g, '\\u003c');
    res.render('pages/game', {
    gameId,
    gameData,
    gameDataJson,
    processing: false
    });
  } catch (error) {
    if (error.response?.status === 404) { //404 means no document stored under that ID
      console.log(`404 branch hit`); 
      if (shouldTrigger(gameId)) {
        triggerPipeline(gameId).catch(err => {
          console.error('Pipeline trigger failed:', err.message);
          inFlight.delete(gameId); // allow a retry
        });
      }
      return res.render('pages/game', {
        gameId,
        gameData: null,
        gameDataJson: 'null',
        processing: true //used for rendering 
      }); 
    }

    console.error('Storage API error:', error.message);
    res.status(502).send('Unable to retrieve game data.');
  }
});

router.get('/game/ready', auth, async (req, res) => {
  const gameId = String(req.query.gameId || '');
  if (!/^[\w-]{1,64}$/.test(gameId)) return res.status(400).end(); //is this a real gameId

  try {
    await getStoredGame(gameId);   // ask storage API 
    res.json({ ready: true });     // success
  } catch (error) {
    if (error.response?.status === 404) {
      console.log(`[ready] ${new Date().toISOString()} ${gameId} -> ready: false`);
      return res.json({ ready: false });  // empty JSON
    }
    res.status(502).end();
  }
});

router.get('/gamesOnDate', auth, async (req, res) => {
  const selectedDate = req.query.date; // date that is queried from calendar click 

  try {
    const { gamesat6, gamesat815 } = await getGamesOnDate(selectedDate);

    const leagues6 = gamesat6.data.leagues.map(league => ({
      ...league,
      games: league.games.map(game => ({
        ...game,
        game_id: `${selectedDate}-1800-${game.sheet}`
      }))
    }));

    const leagues815 = gamesat815.data.leagues.map(league => ({
      ...league,
      games: league.games.map(game => ({
        ...game,
        game_id: `${selectedDate}-2015-${game.sheet}`
      }))
    }));

    res.render('pages/gamesOnDate', {
      selectedDate,
      leagues6,
      leagues815
    });

  } catch (error) {
    console.error('Error fetching curling games:', error.message);
    res.status(500).send('Error loading games');
  }
});


router.put('/game', auth, async(req, res) => {
  try {
    const gameId = req.query.gameId;
    const userId = req.session.user.user_id;
    const query = `UPDATE users 
                   SET saved_games = array_append(saved_games, $1)
                   WHERE user_id = $2
                   AND NOT ($1::text = ANY(COALESCE(saved_games, '{}')));`; 
    const result = await db.result(query, [gameId, userId]);
    res.json({success: true, alreadySaved: result.rowCount === 0});
  } catch (err) {
    console.error(err);
    res.status(500).json({error: 'Cannot save game. Please try again'});
  }
});


module.exports = router;